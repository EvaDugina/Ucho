"""Адресная просьба в беседе. До выбора текст находится только в памяти процесса."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramServerError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from .. import config, lisa_lines
from ..callbacks import acknowledge, remove_buttons
from ..services import reply_quote
from ..telegram_extras import DeleteNotice, EditNotice, SendPrivateNotice
from . import delivery
from .state import token

log = logging.getLogger(__name__)

TTL = 300
SEND_TIMEOUT = 4
CHECK_TIMEOUT = 2
RETRY_DELAY = 0.2
STALE = "Эта кнопка уже не действует. Ответь на мою реплику в беседе ещё раз."
CURRENT = "Это прежняя просьба. Открой последнюю и нажми «Позволяю». Если её нет, повтори вопрос."
RETRY = "Не удалось проверить участие. Нажми «Позволяю» ещё раз через несколько секунд."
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
    ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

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
            item.ready.set()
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
            log.info("group consent: dismiss_failed")


def prepare(runtime, room, message):
    """Вызывается под замком комнаты после сохранения счётчика входа."""
    uid, chat = message.from_user.id, room.chat
    old = runtime.notices.get((chat, uid))
    if old:
        log.info("group consent: superseded")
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
        async with asyncio.timeout(SEND_TIMEOUT):
            async with runtime.locks[chat]:
                if not active(runtime, room, item) or not await runtime.check(room, writing=True):
                    log.info("group consent: offer_unavailable")
                    return
                if not active(runtime, room, item):
                    log.info("group consent: offer_invalidated")
                    return
            notice = await runtime.bot(SendPrivateNotice(
                chat_id=chat, message_thread_id=item.thread or None,
                reply_parameters=ReplyParameters(message_id=item.mid, allow_sending_without_reply=False),
                ephemeral_message_parameters={"receiver_user_id": uid}, **item.content()))
            identifier = getattr(notice, "ephemeral_message_id", None)
            receiver = getattr(notice, "receiver_user", None)
            if receiver and (receiver.get("id") if isinstance(receiver, dict) else receiver.id) != uid:
                log.warning("group consent: receiver_mismatch")
                return
            if type(identifier) is not int or identifier <= 0:
                log.warning("group consent: invalid_receipt")
                return
            item.identifier = identifier
            if not active(runtime, room, item):
                await _dismiss(runtime.bot, chat, item)
    except (TelegramAPIError, TimeoutError, OSError, ValueError) as exc:
        # Никогда не отправляем ту же просьбу без адресата.
        log.warning("group consent: offer_failed %s", type(exc).__name__)
    finally:
        item.ready.set()
        if item.identifier and active(runtime, room, item):
            log.info("group consent: offered")
        if not item.identifier and runtime.notices.get((chat, uid)) is item:
            forget(runtime, chat, uid)


async def _check_participant(runtime, room, item):
    """Повторяем только чтение статуса. Согласие и вопрос записываются один раз."""
    for attempt in range(2):
        if not active(runtime, room, item):
            return "inactive"
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                if not await runtime.check(room, writing=True) or not active(runtime, room, item):
                    return "room_unavailable"
                member = await runtime.bot.get_chat_member(room.chat, item.uid)
        except (TelegramNetworkError, TelegramServerError, TimeoutError, ConnectionError) as exc:
            if attempt:
                log.warning("group consent: check_failed %s", type(exc).__name__)
                return "check_failed"
            log.info("group consent: check_retry %s", type(exc).__name__)
            await asyncio.sleep(RETRY_DELAY)
        except TelegramAPIError as exc:
            log.warning("group consent: check_rejected %s", type(exc).__name__)
            return "check_failed"
        else:
            if not delivery.member(member):
                return "not_member"
            if not active(runtime, room, item):
                return "inactive"
            return None


def _mismatch(msg, item, bot_id):
    receiver = getattr(msg, "receiver_user", None)
    if receiver and (receiver.get("id") if isinstance(receiver, dict) else receiver.id) != item.uid:
        return "wrong_receiver"
    parent = getattr(msg, "reply_to_message", None)
    if parent and parent.message_id != item.mid:
        return "wrong_question"
    identifier = getattr(msg, "ephemeral_message_id", None)
    if msg.message_id != 0 or type(identifier) is not int or identifier <= 0 or identifier != item.identifier:
        return "wrong_card"
    if (getattr(msg, "message_thread_id", None) or 0) != item.thread:
        return "wrong_thread"
    if not getattr(msg, "from_user", None) or msg.from_user.id != bot_id:
        return "wrong_sender"
    return None


async def _apply(runtime, query, update_id):
    msg, uid = query.message, query.from_user.id
    parts = (query.data or "").split(":")
    if (not msg or query.from_user.is_bot or msg.chat.type not in {"group", "supergroup"}
            or len(parts) != 3 or parts[0] != "notice"):
        return "invalid", None
    chat = msg.chat.id
    _, nonce, action = parts
    item = runtime.notices.get((chat, uid))
    # Telegram может доставить нажатие раньше ответа на sendMessage.
    # Ожидание под замком заблокировало бы отправку или отзыв согласия.
    if item and item.nonce == nonce and not item.identifier:
        log.info("group consent: awaiting_receipt")
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await item.ready.wait()
        except TimeoutError:
            return "pending", None

    async with runtime.locks[chat]:
        room = runtime.rooms.get(chat)
        current = runtime.notices.get((chat, uid))
        if not current:
            return "no_pending_notice", None
        if not room or not active(runtime, room, current):
            return "inactive", None
        if current is not item or nonce != item.nonce:
            return "stale", None
        mismatch = _mismatch(msg, item, runtime.bot.id)
        if mismatch:
            return mismatch, None
        if action not in ({"back"} if item.details else {"yes", "no", "info"}):
            return "invalid", None
        if action in {"info", "back"}:
            old = item.nonce
            item.nonce, item.details = token(), not item.details
            try:
                async with asyncio.timeout(SEND_TIMEOUT):
                    await runtime.bot(EditNotice(chat_id=chat, receiver_user_id=uid,
                                                 ephemeral_message_id=item.identifier, **item.content()))
            except (TelegramAPIError, OSError, TimeoutError):
                item.nonce, item.details = old, not item.details
                return "edit_failed", None
            return "edited", None
        if action == "yes":
            failure = await _check_participant(runtime, room, item)
            if failure:
                return failure, None
            panel = room.panels.pop(str(uid), {})
            runtime.store.grant(room, uid, update_id, sender=query.from_user, question=dict(
                uid=uid, text=item.text, ids=[item.mid], at=item.at, thread=item.thread,
                parent=item.parent, kind="direct", entities=item.entities))
            runtime.interrupt(room, automatic_only=True)
            runtime.enqueue(room)
            if panel.get("mid"):
                runtime.cleanup(remove_buttons(runtime.bot, uid, panel["mid"]))
        forget(runtime, chat, uid, dismiss=False)
    return ("accepted" if action == "yes" else "declined"), item


_FEEDBACK = {
    "accepted": "Спасибо! Вопрос принят. Отвечу в беседе.",
    "declined": "Хорошо, не запоминаю.",
    "edited": None,
    "stale": CURRENT,
    "pending": "Карточка ещё отправляется. Нажми кнопку ещё раз через пару секунд.",
    "check_failed": RETRY,
    "not_member": "Не вижу тебя среди участников беседы. Проверь участие и повтори вопрос.",
    "room_unavailable": "Сейчас я не могу ответить в этой беседе. Попробуй позже.",
    "edit_failed": "Не получилось обновить карточку. Нажми ещё раз.",
}


async def handle(runtime, query, update_id):
    result, dismiss = await _apply(runtime, query, update_id)
    # Только фиксированные коды. Текст, nonce, идентификаторы и ответ Telegram не логируем.
    log.info("group consent: %s", result)
    try:
        async with asyncio.timeout(2):
            await acknowledge(query, _FEEDBACK.get(result, STALE))
    except TimeoutError:
        log.warning("group consent: feedback_timeout")
    if dismiss:
        await _dismiss(runtime.bot, query.message.chat.id, dismiss)
    return result in {"accepted", "declined", "edited"}
