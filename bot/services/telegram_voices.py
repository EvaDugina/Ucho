"""Варианты одной реакции. Привязка кнопки проверяется по доставленному сообщению в raw."""
from __future__ import annotations

import asyncio
import logging

from aiogram.types import CallbackQuery, Message

from .. import llm, request_runtime, session, session_log, telegram_ids, userctx
from ..voice_config import TELEGRAM_VOICES
from . import session_messages

log = logging.getLogger(__name__)


def _latest():
    current = session.get()
    if not current:
        return None
    events = session_log.conversation(session_log.session_events(current.id))
    if not events:
        return None
    last = events[-1]
    if last.get("kind") != "reaction" or not last.get("metadata", {}).get("answer_to"):
        return None
    return last


def button_id() -> int | None:
    last = _latest()
    ids = telegram_ids.ChatMessages.current().message_ids(last) if last else []
    return ids[-1] if ids else None


def valid_choice(callback: CallbackQuery) -> bool:
    if not isinstance(callback.message, Message):
        return False
    key = callback.data.removeprefix("voice:")
    last = _latest()
    if not last or key not in TELEGRAM_VOICES:
        return False
    details = last["metadata"]
    ids = telegram_ids.ChatMessages.current().message_ids(last)
    return bool(ids and ids[-1] == callback.message.message_id
                and key != (details.get("variant") or details["voice"]["mask"]))


async def remove_buttons(bot, uid: int, mid: int):
    # Даже если Telegram не разрешил правку, проверка в valid_choice отклонит старую кнопку.
    try:
        async with asyncio.timeout(2):
            await bot.edit_message_reply_markup(chat_id=uid, message_id=mid, reply_markup=None)
    except Exception:
        log.warning("Не удалось убрать кнопки прежней реакции id=%s", mid)


async def clean_context(message: Message) -> dict:
    # Выполняем при приёме команды, до следующей записи из офлайн-очереди.
    async with session.lock_for(userctx.current_uid()):
        old = button_id()
        session.start(domain="everyday")
        session.persist_required()
        if old:
            await remove_buttons(message.bot, message.chat.id, old)
    return {}


async def regenerate(callback: CallbackQuery):
    await callback.answer()
    uid = userctx.current_uid()
    async with session.lock_for(uid):
        request_runtime.check()
        last = _latest()
        key = callback.data.removeprefix("voice:")
        details = last["metadata"]
        source = details["answer_to"]
        events = session_log.session_events(last["session_id"])
        original = next(e for e in events if e["event_id"] == source and e["role"] == "user")
        before = session_log.conversation(events[:events.index(original)])
        previous = "(свободная заметка)" if original["kind"] == "note" else next(
            (e["text"] for e in reversed(before) if e["role"] == "assistant"), "",
        )
        await request_runtime.start_waiting()
        result = await llm.telegram_reaction(
            key, session_log.transcript(last["session_id"], before_answer=source), previous, original["text"],
        )
        await request_runtime.finish_waiting()
        # Ручной вариант не меняет выдержку автоматического выбора и номер хода.
        metadata = {"voice": details["voice"], "variant": key, "answer_to": source}
        if result.get("exhibit") and not any(
            e["metadata"].get("exhibit") for e in events if e.get("metadata", {}).get("answer_to") == source
        ):
            metadata["exhibit"] = result["exhibit"]
        await session_messages.send_question(
            callback.bot, uid, q_num=last["q_num"], domain=last.get("domain", ""), text=result["reaction"],
            plain=True, reply_to_message_id=telegram_ids.ChatMessages.current().message_id(original),
            metadata=metadata,
        )
        await remove_buttons(callback.bot, uid, callback.message.message_id)
