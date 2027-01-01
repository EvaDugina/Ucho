"""Каналы владельца. Подключение не запускает приветствие и планировщик групп."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field

from cryptography.fernet import Fernet

from .. import config
from . import channel_history
from .delivery import member
from .state import token
from .store import _seal, _write

log = logging.getLogger(__name__)


@dataclass
class Channel:
    chat: int
    title: str
    invite: str = field(default_factory=token)
    publication_epoch: str = ""
    stage: str = "pending"
    member_at: int = 0
    member_update: int = 0
    seq: int = 0
    last_mid: int = 0
    revision: int = 0
    notified: bool = False
    paused: bool = False
    history_since: int = 0
    grants: dict[str, str] = field(default_factory=dict)

    @property
    def available(self):
        return self.stage == "active" and not self.paused

    def rename(self, title):
        if title and title != self.title:
            self.title = title
            self.revision += 1
            return True
        return False

    def save(self, store):
        path = store._dir(self.chat) / "channel.bin"
        key = store._key(self.chat, "channel")
        if not key.exists() and not path.exists():
            _write(key, Fernet.generate_key())
        # Внешняя отметка не позволяет восстановить отозванное приглашение из снимка.
        if not self.publication_epoch:
            epoch = token()
            _write(store._permit(self), f"{self.invite}:{epoch}".encode())
            self.publication_epoch = epoch
        _write(path, _seal(key.read_bytes(), asdict(self)))


def load(store, blocked):
    channels = {}
    for path in store.root.glob("-*/channel.bin"):
        chat = None
        try:
            chat = int(path.parent.name)
            if path.is_symlink() or path.parent != store._dir(chat):
                raise ValueError("Недопустимый путь канала")
            key = store._key(chat, "channel").read_bytes()
            channel = Channel(**json.loads(Fernet(key).decrypt(path.read_bytes())))
            if channel.chat != chat:
                raise ValueError("Недействительное подключение")
            if store.permits(channel):
                channel_history.recover(store, channel)
            else:
                # После отката снимка разрешить только новое подключение.
                channel.stage = "left"
                channel.grants.clear()
            channels[chat] = channel
        except Exception as exc:
            if chat is not None:
                blocked.add(chat)
            log.error("Не удалось загрузить канал (%s)", type(exc).__name__)
    return channels


def can_post(status):
    return status.status == "administrator" and getattr(status, "can_post_messages", None) is True


def close(runtime, channel):
    channel.stage = "left"
    channel.revision += 1
    channel.publication_epoch = ""
    if channel.grants:
        channel_history.revoke(runtime.store, channel)
    else:
        channel.save(runtime.store)


async def check(runtime, channel, *, writing=True):
    """Вызывается под блокировкой адресата перед подтверждением и каждой отправкой."""
    if runtime.channels.get(channel.chat) is not channel or not runtime.store.permits(channel):
        return False
    status = await runtime.bot.get_chat_member(channel.chat, runtime.bot.id)
    if not member(status):
        close(runtime, channel)
        return False
    if writing and not can_post(status):
        return False
    chat = await runtime.bot.get_chat(channel.chat)
    if chat.type != "channel" or chat.id != channel.chat or getattr(chat, "is_direct_messages", False):
        return False
    title = chat.title or str(chat.id)
    if channel.rename(title):
        channel.save(runtime.store)
    return True


async def discover(runtime, chat, *, manual=False):
    """Первый пост и выбор через Telegram не подтверждают, кто добавил Лизу."""
    if chat.type != "channel" or getattr(chat, "is_direct_messages", False) or chat.id in runtime.blocked:
        return None
    async with runtime.locks[chat.id]:
        channel = runtime.channels.get(chat.id)
        if channel and channel.stage in {"active", "pending"}:
            if channel.rename(chat.title):
                channel.save(runtime.store)
            return channel
        if channel and not manual:
            return None
        if not member(await runtime.bot.get_chat_member(chat.id, runtime.bot.id)):
            return None
        channel = Channel(chat.id, chat.title or str(chat.id), seq=channel.seq if channel else 0)
        channel.save(runtime.store)
        runtime.channels[chat.id] = channel
        return channel


async def membership(runtime, event, update_id):
    if getattr(event.chat, "is_direct_messages", False) or event.chat.id in runtime.blocked:
        return None
    chat = event.chat.id
    async with runtime.locks[chat]:
        previous = runtime.channels.get(chat)
        at = int(event.date.timestamp())
        if previous and (at, update_id) <= (previous.member_at, previous.member_update):
            return None
        joined = not member(event.old_chat_member)
        if not member(event.new_chat_member):
            if previous:
                previous.member_at, previous.member_update = at, update_id
                close(runtime, previous)
            return None
        if not previous or previous.stage == "left" or joined:
            if previous and previous.stage != "left":
                close(runtime, previous)
            channel = Channel(chat, event.chat.title or str(chat), seq=previous.seq if previous else 0)
            if joined and event.from_user.id == config.OWNER_TELEGRAM_ID:
                channel.stage = "active"
        else:
            channel = previous
        channel.member_at, channel.member_update = at, update_id
        channel.rename(event.chat.title)
        channel.save(runtime.store)
        runtime.channels[chat] = channel
        return channel if channel.stage == "pending" and not channel.notified else None
