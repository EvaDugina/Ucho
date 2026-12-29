"""Ручное повторение пропущенной просьбы через работающий процесс бота."""
from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram.types import ReplyParameters

from .. import config
from ..telegram_extras import CheckOriginal, DeleteNotice
from . import consent, delivery


async def _original(bot, chat, mid):
    # В ссылке Telegram нет автора. Из ответа на адресную служебную реплику
    # берём исходное сообщение, если Telegram его вернул. Публичной замены нет.
    owner = config.OWNER_TELEGRAM_ID
    if not delivery.member(await bot.get_chat_member(chat, owner)):
        return None
    probe = await bot(CheckOriginal(
        chat_id=chat, ephemeral_message_parameters={"receiver_user_id": owner},
        reply_parameters=ReplyParameters(message_id=mid, allow_sending_without_reply=False)))
    key = getattr(probe, "ephemeral_message_id", None)
    if not key or probe.chat.id != chat or probe.message_id != 0:
        return None
    try:
        receiver = getattr(probe, "receiver_user", None)
        if receiver and (receiver.get("id") if isinstance(receiver, dict) else receiver.id) != owner:
            return None
        return probe.reply_to_message
    finally:
        await bot(DeleteNotice(chat_id=chat, receiver_user_id=owner, ephemeral_message_id=key))


async def repeat(runtime, *, chat, mid, minute, text, author_id, parent_text):
    """Идентификатор участника и текст для ответа принимаем только от Telegram."""
    room = runtime.rooms.get(chat)
    if (not room or not room.available or not room.admin or runtime.replaying or runtime.paused()
            or getattr(runtime, "offline", None) or mid > room.last_mid or not text or not parent_text
            or type(author_id) is not int or author_id <= 0):
        return "unavailable"
    epoch = room.publication_epoch
    # Telegram не вкладывает в reply_to_message ещё один ответ. Сверяем
    # адрес исходной реплики Лизы по единственному совпадению в её журнале.
    parents = [r for r in runtime.store.events(room, outgoing_only=True)
               if r["ids"] and max(r["ids"]) < mid and parent_text in r["text"]]
    if len(parents) != 1 or len(parents[0]["ids"]) != 1:
        return "unknown_parent"
    parent = parents[0]
    if any(r["parent"] == mid and r["kind"] == "reply"
           for r in runtime.store.events(room, after=parent["seq"], outgoing_only=True)):
        return "already_answered"
    bot = runtime.bot
    if (await bot.get_chat_member(chat, bot.id)).status != "administrator":
        return "not_admin"
    msg = await _original(bot, chat, mid)
    if not msg:
        return "missing_original"
    user = msg.from_user
    # На снимке владелец видит имя из своей адресной книги. Оно может
    # отличаться от имени профиля, а у разных людей имена могут совпадать.
    if not user or user.is_bot or msg.sender_chat or user.id != author_id:
        return "wrong_author"
    if (msg.chat.id != chat or msg.message_id != mid or msg.forward_origin or msg.external_reply
            or msg.edit_date or msg.date.timestamp() < room.joined):
        return "wrong_source"
    if not msg.text or msg.text.strip() != text.strip():
        return "wrong_text"
    if int(msg.date.timestamp()) // 60 != minute:
        return "wrong_minute"
    if (consent.topic(msg) != parent["thread"]
            or (msg.reply_to_message and msg.reply_to_message.message_id not in parent["ids"])):
        return "wrong_parent"
    if not delivery.member(await bot.get_chat_member(chat, user.id)):
        return "not_member"
    async with runtime.locks[chat]:
        if (runtime.rooms.get(chat) is not room or not room.available or not room.admin
                or room.publication_epoch != epoch or runtime.replaying or runtime.paused()
                or getattr(runtime, "offline", None) or str(user.id) in room.grants
                or (chat, user.id) in runtime.notices):
            return "inactive"
        offer = consent.prepare(runtime, room, msg, original_id=parent["ids"][0])
    return "offered" if offer and await offer() else "unconfirmed"


@asynccontextmanager
async def local_requests(runtime):
    # Только внутри контейнера, каталог 0700. Параметры не пишем в файл,
    # журнал или командную строку. Повтор не создаёт второго polling.
    used = set()

    async def handle(reader, writer):
        try:
            async with asyncio.timeout(25):
                request = json.loads(await reader.readline())
                key = request["chat"], request["mid"]
                if key in used:
                    result = "duplicate"
                else:
                    used.add(key)
                    result = await repeat(runtime, **request)
        except Exception as exc:
            # Ошибка Telegram может содержать исходный текст.
            result = type(exc).__name__
        writer.write(result.encode() + b"\n")
        writer.close()

    with tempfile.TemporaryDirectory(prefix="ucho-consent-") as folder:
        path = Path(folder) / "request.sock"
        async with await asyncio.start_unix_server(handle, path, limit=16384):
            yield path
