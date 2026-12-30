"""Адресная просьба и согласие в группе или личке. До выбора храним только привязку."""
from __future__ import annotations

import asyncio
import logging
import re

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramServerError
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    ReplyParameters,
)

from .. import formatting
from ..callbacks import remove_buttons
from ..services import reply_quote, start_caption
from ..telegram_extras import CheckOriginal, DeleteNotice, PrivateReminder, SendPrivateNotice
from . import delivery
from .state import token

log = logging.getLogger(__name__)
SEND_TIMEOUT = 4
CHECK_TIMEOUT = 2
RETRY_DELAY = 0.2
STALE = "Эта кнопка уже не действует. Ответь на мою реплику в беседе ещё раз."
RETRY = "Не удалось проверить участие. Нажми «Разрешить» ещё раз через несколько секунд."
ASK = (
    "Я уже собралась ответить, а спросить забыла. Позволишь ли ты мне увидеть и помнить "
    "твои слова? Господи, ведь сейчас я слепа как старуха!"
)
REMINDER = "Ты не позволил мне видеть и помнить твои слова."
TERMS = (
    "Нажимая «Разрешить», вы соглашаетесь на сохранение вашего последнего обращения к Лизе "
    "и последующих сообщений, доступных ей в беседе «{title}». Также сохраняются данные "
    "вашего профиля Telegram и ваши реакции на сообщения Лизы.\n\n"
    "Данные хранятся без ограничения срока. Лиза использует их для подготовки ответов, "
    "которые видны участникам беседы.\n\n"
    "Отозвать согласие можно в любой момент через /start g_mine."
)
ACCEPTED = "Спасибо! Отвечу на твоё последнее обращение в беседе."
REPEAT = "Спасибо! Не смогла прочитать последнее обращение. Повтори его, пожалуйста, в беседе."
LINK = re.compile(r"(ask|info)_([\w-]{16})_([\w-]{16})")


def topic(message):
    # В обычной супергруппе Telegram тоже может передать номер цепочки ответов.
    return (message.message_thread_id or 0) if message.is_topic_message else 0


async def mentioned(bot, message):
    names = [e.extract_from(message.text).casefold() for e in message.entities or () if e.type == "mention"]
    if not names:
        return False
    username = (await bot.me()).username
    return bool(username and "@" + username.casefold() in names)


def link(text, words, url):
    start = text.rindex(words)
    return MessageEntity(type="text_link", offset=formatting.units(text[:start]),
                         length=formatting.units(words), url=url)


async def url(bot, room, item, *, details=False):
    username = (await bot.me()).username
    if not username:
        raise ValueError("У бота нет имени для перехода в личку")
    action = "info" if details else "ask"
    return f"https://t.me/{username}?start=g_{action}_{room.invite}_{item['nonce']}"


def card(target, nonce):
    button = InlineKeyboardButton(text="Разрешить", callback_data=f"notice:{nonce}:accept")
    return dict(photo=FSInputFile(start_caption.MIRROR), caption=ASK,
                caption_entities=[link(ASK, "увидеть и помнить", target)],
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))


def pending(room, uid):
    # Отдельный раздел panels сохраняется и при чтении архива предыдущей версией.
    item = room.panels.get("_requests", {}).get(str(uid))
    if (item and room.available and room.admin and str(uid) not in room.grants
            and item["invite"] == room.invite and item["epoch"] == room.publication_epoch):
        return item


def forget(runtime, chat, uid=None):
    """Вызывается под замком. Вызывающий сохраняет комнату вместе с изменением прав."""
    room = runtime.rooms[chat]
    requests = room.panels.get("_requests", {})
    for key in list(requests) if uid is None else [str(uid)]:
        requests.pop(key, None)
        if room.panels.get(key, {}).get("request"):
            room.panels.pop(key)
    if not requests:
        room.panels.pop("_requests", None)


def _active(runtime, room, uid, item, *, confirming=False):
    return (runtime.rooms.get(room.chat) is room and pending(room, uid) is item
            and not runtime.paused()
            and (confirming or not runtime.replaying and not getattr(runtime, "offline", None)))


def prepare(runtime, room, message, *, original_id=0):
    """Сохраняем привязку и счётчик входа вместе. Отправка выполняется после приёма."""
    if not room.admin or runtime.paused():
        return
    uid, mid = message.from_user.id, message.message_id
    item = pending(room, uid)
    if not item:
        if runtime.replaying or getattr(runtime, "offline", None):
            return
        item = dict(invite=room.invite, epoch=room.publication_epoch, nonce=token(), offered=False)
        room.panels.setdefault("_requests", {})[str(uid)] = item
    parent = message.reply_to_message
    thread = topic(message)
    item.update(mid=mid, at=int(message.date.timestamp()), thread=thread,
                parent=parent.message_id if parent and parent.chat.id == room.chat else original_id)

    # Отложенная отправка не удерживает сообщение Telegram с текстом и профилем.
    async def offer():
        return await send(runtime, room, uid, item, mid, thread)

    if _active(runtime, room, uid, item):
        return offer


def _receipt(notice, uid):
    key = getattr(notice, "ephemeral_message_id", None)
    receiver = getattr(notice, "receiver_user", None)
    if receiver and (receiver.get("id") if isinstance(receiver, dict) else receiver.id) != uid:
        return None
    if type(key) is int and key > 0 and getattr(notice, "message_id", None) == 0:
        return key


async def send(runtime, room, uid, item, mid, thread, *, replace_legacy=False):
    chat = room.chat
    # Две быстрые реплики не должны породить две фотографии. Не считаем
    # просьбу показанной до получения адресной квитанции Telegram.
    async with runtime.locks[chat]:
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                if (not _active(runtime, room, uid, item) or not await runtime.check(room, writing=True)
                        or not _active(runtime, room, uid, item)):
                    return
                if replace_legacy and (not item["offered"] or "card" in item or item["mid"] != mid):
                    return
                target = await url(runtime.bot, room, item)
                params = dict(chat_id=chat, message_thread_id=thread or None,
                              reply_parameters=ReplyParameters(message_id=mid, allow_sending_without_reply=False),
                              ephemeral_message_parameters={"receiver_user_id": uid})
                if item["offered"] and not replace_legacy:
                    method = PrivateReminder(**params, text=REMINDER,
                                             entities=[link(REMINDER, "видеть и помнить", target)])
                else:
                    method = SendPrivateNotice(**params, **card(target, item["nonce"]))
                notice = await runtime.bot(method)
                identifier = _receipt(notice, uid)
                if not identifier or notice.chat.id != chat:
                    log.warning("group consent: invalid_receipt")
                    return
        except (TelegramAPIError, TimeoutError, OSError, ValueError) as exc:
            log.warning("group consent: offer_failed %s", type(exc).__name__)
            return
        if isinstance(method, SendPrivateNotice):
            # Новое обращение меняет цель ответа, но не адрес первой кнопки.
            item["card"] = dict(identifier=identifier, mid=mid, thread=thread)
            item["offered"] = True
            runtime.store.save(room)
            log.info("group consent: offered")
        else:
            log.info("group consent: reminded")
        return True


async def original(bot, chat, mid, receiver, *, thread=0):
    # Telegram возвращает оригинал внутри ответа. Служебная реплика адресная,
    # без текста вопроса. Если Telegram не вернул оригинал, публичной замены нет.
    probe = await bot(CheckOriginal(
        chat_id=chat, message_thread_id=thread or None, ephemeral_message_parameters={"receiver_user_id": receiver},
        text="Проверяю, на какое сообщение ответить.",
        reply_parameters=ReplyParameters(message_id=mid, allow_sending_without_reply=False)))
    key = _receipt(probe, receiver)
    if not key or probe.chat.id != chat:
        return None
    try:
        return probe.reply_to_message
    finally:
        try:
            async with asyncio.timeout(2):
                await bot(DeleteNotice(chat_id=chat, receiver_user_id=receiver, ephemeral_message_id=key))
        except (TelegramAPIError, TimeoutError, OSError, ValueError):
            log.info("group consent: dismiss_failed")


async def _question(bot, room, uid, item):
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            msg = await original(bot, room.chat, item["mid"], uid, thread=item["thread"])
    except (TelegramAPIError, TimeoutError, OSError, ValueError):
        return None
    if (not msg or not msg.from_user or msg.from_user.is_bot or msg.from_user.id != uid or msg.sender_chat
            or msg.chat.id != room.chat or msg.message_id != item["mid"] or topic(msg) != item["thread"]
            or int(msg.date.timestamp()) != item["at"] or msg.date.timestamp() < room.joined
            or msg.edit_date or msg.forward_origin or msg.external_reply or msg.is_automatic_forward
            or not msg.text or not msg.text.strip() or msg.text.lstrip().startswith("/")
            or (msg.reply_to_message and msg.reply_to_message.message_id != item["parent"])):
        return None
    return dict(uid=uid, text=msg.text, ids=[item["mid"]], at=item["at"], thread=item["thread"],
                parent=item["parent"], kind="direct", entities=reply_quote.source(msg, msg.text).get("entities", []))


async def confirm_card(runtime, query, update_id):
    """Квитанцию первой карточки проверяем под тем же замком, что и отправку."""
    msg, sender = query.message, query.from_user
    if (not msg or msg.chat.type not in {"group", "supergroup"} or sender.is_bot
            or not getattr(msg, "from_user", None) or msg.from_user.id != runtime.bot.id):
        return STALE
    chat, uid = msg.chat.id, sender.id
    async with runtime.locks[chat]:
        room = runtime.rooms.get(chat)
        item = pending(room, uid) if room else None
        card_info = item.get("card") if item else None
        parent = msg.reply_to_message
        if (not card_info or query.data != f"notice:{item['nonce']}:accept"
                or _receipt(msg, uid) != card_info["identifier"] or topic(msg) != card_info["thread"]
                or (parent and (parent.chat.id != chat or parent.message_id != card_info["mid"]))):
            return STALE
        panel = room.panels.get(str(uid), {})
        result = await confirm(runtime, room, sender, item["nonce"], update_id)
        if not result:
            return RETRY if pending(room, uid) else STALE
        if panel.get("mid") and panel.get("request") == item["nonce"]:
            runtime.cleanup(remove_buttons(runtime.bot, uid, panel["mid"]))
        return result


async def confirm(runtime, room, sender, nonce, update_id):
    """Из проверенной карточки или личной панели под замком комнаты."""
    uid = sender.id
    item = pending(room, uid)

    def valid():
        # Во время разбора накопленных обновлений очередь ответов ждёт runtime.tick().
        return _active(runtime, room, uid, item, confirming=True)

    if not item or item["nonce"] != nonce or not valid():
        return None
    for attempt in range(2):
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                if not await runtime.check(room, writing=True) or not valid():
                    return None
                member = await runtime.bot.get_chat_member(room.chat, uid)
            if not delivery.member(member) or not valid():
                return None
            break
        except (TelegramNetworkError, TelegramServerError, TimeoutError, ConnectionError):
            if attempt:
                return None
            await asyncio.sleep(RETRY_DELAY)
        except TelegramAPIError:
            return None
    question = await _question(runtime.bot, room, uid, item)
    if not valid():
        return None
    forget(runtime, room.chat, uid)
    runtime.store.grant(room, uid, update_id, sender=sender, question=question)
    if question is None:
        log.info("group consent: missing_original")
        return REPEAT
    runtime.interrupt(room, automatic_only=True)
    runtime.enqueue(room)
    log.info("group consent: accepted")
    return ACCEPTED
