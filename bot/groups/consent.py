"""Адресная просьба в беседе. До выбора текст находится только в памяти процесса."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from .. import config, lisa_lines
from ..callbacks import remove_buttons
from ..services import reply_quote
from ..telegram_extras import DeleteNotice, EditNotice, SendPrivateNotice
from . import delivery
from .state import token

TTL = 300
ASK = (
    "Я уж было собралась ответить, а спросить забыла. Позволишь мне запомнить этот вопрос "
    "и дальше запоминать твои слова в этой беседе? Отвечу здесь, при всех."
)


async def mentioned(bot, message):
    names = [e.extract_from(message.text).casefold() for e in message.entities or () if e.type == "mention"]
    if not names:
        return False
    username = (await bot.me()).username
    return bool(username and "@" + username.casefold() in names)


@dataclass
class Notice:
    invite: str
    epoch: str
    uid: int
    mid: int
    at: int
    thread: int
    parent: int
    deadline: int
    text: str = field(repr=False)
    entities: list = field(default_factory=list, repr=False)
    nonce: str = field(default_factory=token)
    identifier: int = 0
    details: bool = False
    timer: asyncio.TimerHandle | None = None

    def content(self):
        if self.details:
            body = ("Разрешение включает последний вопрос, на который я сейчас отвечу. "
                    "Прежние сообщения не забираю.\n\n" +
                    lisa_lines.DETAILS.format(provider=config.LLM_PROVIDER_NAME) +
                    "\n\nОтозвать разрешение можно в личке через /start g_mine.")
            actions = [[("Назад", "back")]]
        else:
            body = ASK
            actions = [[("Позволяю", "yes"), ("Не сейчас", "no")], [("А что ты будешь помнить?", "info")]]
        return dict(text=body, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"notice:{self.nonce}:{action}")
             for label, action in row] for row in actions
        ]))


def forget(runtime, chat, uid=None, *, dismiss=True):
    for key in list(runtime.notices):
        if key[0] == chat and (uid is None or key[1] == uid):
            item = runtime.notices.pop(key)
            item.text = ""
            if item.timer:
                item.timer.cancel()
            if dismiss and item.identifier:
                runtime.cleanup(_dismiss(runtime.bot, chat, item))


def active(runtime, room, item):
    return (runtime.rooms.get(room.chat) is room and room.available and room.admin
            and not runtime.paused() and not runtime.replaying and not getattr(runtime, "offline", None)
            and room.invite == item.invite and room.publication_epoch == item.epoch
            and str(item.uid) not in room.grants and runtime.now() < item.deadline
            and runtime.notices.get((room.chat, item.uid)) is item)


async def _dismiss(bot, chat, item):
    if item.identifier:
        try:
            async with asyncio.timeout(2):
                await bot(DeleteNotice(chat_id=chat, receiver_user_id=item.uid,
                                       ephemeral_message_id=item.identifier))
        except (TelegramAPIError, TimeoutError, OSError, ValueError):
            # Право кнопки уже погашено, даже если клиент ещё видит её.
            pass


def prepare(runtime, room, message):
    """Вызывается под замком комнаты после сохранения счётчика входа."""
    uid, chat = message.from_user.id, room.chat
    old = runtime.notices.get((chat, uid))
    forget(runtime, chat, uid, dismiss=False)
    if not room.admin or runtime.replaying or runtime.paused():
        if old and old.identifier:
            runtime.cleanup(_dismiss(runtime.bot, chat, old))
        return
    parent = message.reply_to_message
    item = Notice(room.invite, room.publication_epoch, uid, message.message_id, int(message.date.timestamp()),
                  (message.message_thread_id or 0) if message.is_topic_message else 0,
                  parent.message_id if parent and parent.chat.id == chat else 0,
                  runtime.now() + TTL, message.text, entities=reply_quote.source(message, message.text).get("entities", []))
    runtime.notices[chat, uid] = item
    item.timer = asyncio.get_running_loop().call_later(TTL, forget, runtime, chat, uid)

    async def offer():
        await send(runtime, room, item, old)

    return offer


async def send(runtime, room, item, old):
    chat, uid = room.chat, item.uid
    try:
        if old:
            await _dismiss(runtime.bot, chat, old)
        async with asyncio.timeout(4):
            async with runtime.locks[chat]:
                if not active(runtime, room, item) or not await runtime.check(room, writing=True):
                    return
                if not active(runtime, room, item):
                    return
            notice = await runtime.bot(SendPrivateNotice(
                chat_id=chat, message_thread_id=item.thread or None,
                reply_parameters=ReplyParameters(message_id=item.mid, allow_sending_without_reply=False),
                ephemeral_message_parameters={"receiver_user_id": uid}, **item.content()))
            identifier = getattr(notice, "ephemeral_message_id", None)
            receiver = getattr(notice, "receiver_user", None)
            if receiver and (receiver.get("id") if isinstance(receiver, dict) else receiver.id) != uid:
                return
            if type(identifier) is int and identifier > 0:
                item.identifier = identifier
                if not active(runtime, room, item):
                    await _dismiss(runtime.bot, chat, item)
    except (TelegramAPIError, TimeoutError, OSError, ValueError):
        # Никогда не отправляем ту же просьбу без адресата.
        return
    finally:
        if not item.identifier and runtime.notices.get((chat, uid)) is item:
            forget(runtime, chat, uid)


async def handle(runtime, query, update_id):
    msg, uid = query.message, query.from_user.id
    if not msg or query.from_user.is_bot or msg.chat.type not in {"group", "supergroup"}:
        return False
    chat = msg.chat.id
    async with runtime.locks[chat]:
        room = runtime.rooms.get(chat)
        item = runtime.notices.get((chat, uid))
        if not item or not room or not active(runtime, room, item):
            return False
        receiver = getattr(msg, "receiver_user", None)
        if receiver:
            actual = receiver.get("id") if isinstance(receiver, dict) else receiver.id
            if actual != uid:
                return False
        parent = getattr(msg, "reply_to_message", None)
        if parent and parent.message_id != item.mid:
            return False
        parts = (query.data or "").split(":")
        if (msg.message_id != 0 or len(parts) != 3 or parts[:2] != ["notice", item.nonce] or not item.identifier
                or getattr(msg, "ephemeral_message_id", None) != item.identifier
                or (getattr(msg, "message_thread_id", None) or 0) != item.thread
                or not getattr(msg, "from_user", None) or msg.from_user.id != runtime.bot.id):
            return False
        action = parts[2]
        if action not in ({"back"} if item.details else {"yes", "no", "info"}):
            return False
        if action in {"info", "back"}:
            old = item.nonce
            item.nonce, item.details = token(), not item.details
            try:
                async with asyncio.timeout(4):
                    await runtime.bot(EditNotice(chat_id=chat, receiver_user_id=uid,
                                                 ephemeral_message_id=item.identifier, **item.content()))
            except (TelegramAPIError, OSError, TimeoutError):
                item.nonce, item.details = old, not item.details
                return False
            return True
        if action == "yes":
            try:
                if (not await runtime.check(room, writing=True)
                        or not delivery.member(await runtime.bot.get_chat_member(chat, uid))
                        or not active(runtime, room, item)):
                    return False
            except (TelegramAPIError, OSError, TimeoutError):
                return False
            panel = room.panels.pop(str(uid), {})
            runtime.store.grant(room, uid, update_id, sender=query.from_user, question=dict(
                uid=uid, text=item.text, ids=[item.mid], at=item.at, thread=item.thread,
                parent=item.parent, kind="direct", entities=item.entities))
            runtime.interrupt(room, automatic_only=True)
            runtime.enqueue(room)
            if panel.get("mid"):
                runtime.cleanup(remove_buttons(runtime.bot, uid, panel["mid"]))
        forget(runtime, chat, uid, dismiss=False)
    await _dismiss(runtime.bot, chat, item)
    return True
