"""Telegram-команды и raw-first диалог Уха.

Здесь намеренно нет графа, доменных профилей и legacy-команд. Любой принятый
пользовательский текст проходит единый путь: session-log → mood → personality.
"""
from __future__ import annotations

import asyncio
import html
import logging
from contextlib import suppress
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from . import (
    diary,
    ratelimit,
    session,
    session_log,
    userctx,
    vault,
)
from .commands import BOT_COMMANDS, set_owner_commands
from .config import DOMAINS
from .errors import LLMError, VaultError
from .llm import ask_next
from .middleware import AccessMiddleware
from .services import (
    conversation_service,
    deletion_service,
    diary_delivery,
    note_service,
    session_messages,
    voice_service,
)
from .validation import MAX_USER_TEXT, safe_user_text

log = logging.getLogger(__name__)
router = Router()
router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())

LETA_CHAT_PURGE_DELAY_SECONDS = 0.08
PENDING_ANALYSIS_MESSAGE = (
    "Не удалось завершить анализ. Сообщение сохранено и будет обработано после "
    "восстановления связи с LLM."
)


async def _answer_llm_failure(message: Message, exc: LLMError) -> None:
    await message.answer(exc.user_message if exc.billing else PENDING_ANALYSIS_MESSAGE)


async def _answer_callback_llm_failure(callback: CallbackQuery, exc: LLMError) -> None:
    if exc.billing:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        await callback.bot.send_message(chat_id, exc.user_message)
    else:
        await callback.answer(exc.user_message, show_alert=True)


_DOMAIN_LABELS = session_messages.DOMAIN_LABELS


def _ask_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=_DOMAIN_LABELS.get(domain, domain), callback_data=f"ask:{domain}")
        for domain in DOMAINS
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="Пусть бот выберет сам", callback_data="ask:any")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_payload(bot: Bot, chat_id: int, payload: conversation_service.ReactionPayload) -> None:
    await session_messages.send_question(
        bot,
        chat_id,
        q_num=payload.q_num,
        domain=payload.domain,
        text=payload.text,
        plain=True,
        reply_to_message_id=payload.reply_to_user_message_id,
        metadata=payload.metadata,
    )


async def _accept_text(message: Message, raw: str) -> str | None:
    clean, truncated = safe_user_text(raw)
    if not clean:
        await message.answer("Пустой ответ. Напиши хоть что-то.")
        return None
    if truncated:
        vault.append_log("warn", "user_text_truncated", f"len={len(raw)}>{MAX_USER_TEXT}")
        await message.answer(f"⚠ Ответ длиннее {MAX_USER_TEXT} символов — хвост обрезан.")
    return clean


async def _process_current_text(
    message: Message,
    clean: str,
    *,
    event_kind: str = "answer",
    metadata: dict | None = None,
) -> None:
    uid = userctx.current_uid()
    if ratelimit.is_inflight(uid):
        if not session.has_pending(session.get()):
            await _ingest_note(message, clean)
            return
        session.enqueue_answer(
            clean,
            message_id=message.message_id,
            at=message.date,
            reply_to_message_id=(
                message.reply_to_message.message_id if message.reply_to_message else None
            ),
            source=event_kind,
            metadata=metadata,
        )
        await message.answer(ratelimit.BUSY_MESSAGE)
        return
    acquired = ratelimit.try_acquire(uid)
    try:
        async with session.lock_for(uid):
            payload = await conversation_service.process_probe_answer(
                clean,
                message_id=message.message_id,
                at=message.date,
                reply_to_message_id=(
                    message.reply_to_message.message_id if message.reply_to_message else None
                ),
                event_kind=event_kind,
                metadata=metadata,
            )
            if payload is not None:
                await _send_payload(message.bot, message.chat.id, payload)
            await _drain_queued(message)
    except LLMError as exc:
        log.warning("process_answer unavailable; pending raw answer kept")
        await _answer_llm_failure(message, exc)
    finally:
        if acquired:
            ratelimit.release(uid)


async def _drain_queued(message: Message) -> None:
    """Дожать merge-slot в том же single-flight после текущего LLM-хода."""
    while session.has_queued():
        item = session.pop_queued_answer()
        if not isinstance(item, dict):
            return
        fragments = item.get("fragments")
        last = fragments[-1] if isinstance(fragments, list) and fragments else {}
        payload = await conversation_service.process_probe_answer(
            str(item.get("text") or ""),
            message_id=last.get("message_id"),
            at=last.get("at"),
            reply_to_message_id=last.get("reply_to_message_id"),
            question=str(item.get("question") or ""),
            domain_hint=item.get("domain"),
            q_num=item.get("origin_q_num"),
            session_context_snapshot=str(item.get("session_context") or ""),
            event_kind="note" if last.get("source") == "note" else "answer",
            raw_event_id=last.get("event_id"),
            metadata=item.get("metadata") if isinstance(item.get("metadata"), dict) else None,
        )
        if payload is not None:
            await _send_payload(message.bot, message.chat.id, payload)


async def _ingest_note(message: Message, clean: str) -> None:
    payload = None
    uid = userctx.current_uid()
    if ratelimit.is_inflight(uid) and session.has_pending():
        session.enqueue_answer(clean, message_id=message.message_id, at=message.date,
                               source="note", metadata={"source": "plain_text"})
        await message.answer(ratelimit.BUSY_MESSAGE)
        return
    acquired = ratelimit.try_acquire(uid)
    try:
        async with session.lock_for(uid):
            payload = await note_service.ingest_note(
                clean,
                at=message.date,
                message_id=message.message_id,
            )
            if payload is not None:
                await _send_payload(message.bot, message.chat.id, payload)
            await _drain_queued(message)
    except LLMError as exc:
        log.warning("note analysis unavailable; pending raw note kept")
        await _answer_llm_failure(message, exc)
    finally:
        if acquired:
            ratelimit.release(uid)


async def _generate_question(
    bot: Bot,
    chat_id: int,
    *,
    domain: str | None,
    hint: str | None = None,
) -> None:
    uid = userctx.current_uid()
    async with session.lock_for(uid):
        with suppress(Exception):
            await bot.send_chat_action(chat_id, "typing")
        decision = await voice_service.choose(
            "ask", message=hint or "",
            transcript=session_log.latest_user_session_transcript(max_chars=8_000),
            task_context={"domain": domain},
        )
        result = await ask_next(
            domain=domain,
            hint=hint,
            mask=decision["mask"],
        )
        selected_domain = str(result.get("domain") or domain or "everyday")
        if selected_domain not in DOMAINS:
            selected_domain = "everyday"
        question = str(result["question"]).strip()
        current = session.start(domain=selected_domain)
        q_num = vault.next_q_num()
        session.set_question(
            question,
            selected_domain,
            q_num=q_num,
            metadata={"source": "ask", "topic": selected_domain, "voice": decision},
        )
        current.main_question = question
        session.persist()
        await session_messages.send_question(
            bot,
            chat_id,
            q_num=q_num,
            domain=selected_domain,
            text=question,
            metadata={"source": "ask", "topic": selected_domain, "voice": decision},
        )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    try:
        await set_owner_commands(message.bot)
    except Exception:
        log.exception("failed to set commands after /start")
    await message.answer_photo(
        photo=FSInputFile(Path(__file__).parent / "assets" / "start-mirror.png"),
        has_spoiler=True,
        caption="Пришли мне текст, и я сохраню его навсегда в своем зеркальце",
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    commands = "\n".join(f"/{item.command} — {item.description}" for item in BOT_COMMANDS)
    await message.answer(f"Для записи в дневнике просто пришли текст.\n\n{commands}")


@router.message(Command("pebble"))
async def cmd_pebble(message: Message) -> None:
    await message.answer("Больно.")


@router.message(Command("miniature", "telo"))
async def cmd_manual_reply(message: Message, command: CommandObject) -> None:
    try:
        await diary_delivery.send_manual_reply(
            message.bot, message.chat.id, message.message_id,
            kind="telo" if command.command == "telo" else "margins",
        )
    except LLMError as exc:
        await message.answer(exc.user_message)


@router.message(Command("ask"))
async def cmd_ask(message: Message, command: CommandObject) -> None:
    argument = (command.args or "").strip()
    if not argument:
        await message.answer("Выбери тему:", reply_markup=_ask_keyboard())
        return
    domain = argument.lower() if argument.lower() in DOMAINS else None
    hint = None
    if domain is None:
        hint, truncated = safe_user_text(argument, limit=2000)
        if not hint:
            await message.answer("Использование: /ask [тема или затравка]")
            return
        if truncated:
            await message.answer("⚠ Затравка обрезана до 2000 символов.")
    uid = userctx.current_uid()
    if not ratelimit.try_acquire(uid):
        await message.answer(ratelimit.BUSY_MESSAGE)
        return
    try:
        await _generate_question(message.bot, message.chat.id, domain=domain, hint=hint)
    except LLMError as exc:
        log.warning("ask unavailable")
        await message.answer(exc.user_message)
    finally:
        ratelimit.release(uid)


@router.callback_query(F.data.startswith("ask:"))
async def cb_ask_domain(callback: CallbackQuery) -> None:
    value = (callback.data or "").split(":", 1)[1]
    if value != "any" and value not in DOMAINS:
        await callback.answer("Неизвестная тема", show_alert=True)
        return
    await callback.answer()
    uid = userctx.current_uid()
    if not ratelimit.try_acquire(uid):
        await callback.bot.send_message(callback.from_user.id, ratelimit.BUSY_MESSAGE)
        return
    try:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        await _generate_question(
            callback.bot,
            chat_id,
            domain=None if value == "any" else value,
        )
        if callback.message:
            try:
                await callback.bot.delete_message(
                    chat_id=chat_id,
                    message_id=callback.message.message_id,
                )
            except TelegramAPIError:
                log.warning("failed to delete ask topic menu", exc_info=True)
    except LLMError as exc:
        log.warning("ask callback unavailable")
        await _answer_callback_llm_failure(callback, exc)
    finally:
        ratelimit.release(uid)


@router.message(Command("mirror"))
async def cmd_mirror(message: Message) -> None:
    uid = userctx.current_uid()
    try:
        async with session.lock_for(uid):
            report = await diary.mirror()
            for chunk in session_messages.split_for_telegram(report):
                await message.answer(chunk)
    except LLMError as exc:
        log.warning("mirror unavailable")
        await message.answer(exc.user_message)


@router.message(Command("leta"))
async def cmd_leta(message: Message, command: CommandObject) -> None:
    uid = int(userctx.current_uid() or 0)
    expected = deletion_service.confirmation_args(uid)
    if (command.args or "").strip() != expected:
        await message.answer(
            "Это удалит записи дневника, наблюдения, профиль и историю рассылок. "
            "Резервные снимки удаляются по расписанию ротации.\n\n"
            f"Для подтверждения отправь:\n<code>{html.escape(deletion_service.confirmation_command(uid))}</code>",
            parse_mode="HTML",
        )
        return
    message_ids = deletion_service.collect_chat_message_ids(
        extra_ids=[message.message_id],
        fill_until_message_id=message.message_id,
    )
    try:
        async with session.lock_for(uid):
            deletion_service.delete_current_user_data()
    except VaultError:
        await message.answer("Проверка безопасности не прошла. Я не удалила данные.")
        return
    await _delete_chat_messages_after_leta(message, message_ids)
    await message.answer("Активные личные данные удалены. Старые снимки остаются до ротации.")


async def _delete_chat_messages_after_leta(
    message: Message,
    message_ids: list[int | None],
    *,
    delete_delay: float | None = None,
) -> None:
    delay = LETA_CHAT_PURGE_DELAY_SECONDS if delete_delay is None else delete_delay
    for message_id in sorted({int(value) for value in message_ids if value is not None}):
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=message_id)
        except Exception:
            log.debug("telegram chat purge skipped message_id=%s", message_id)
        if delay > 0:
            await asyncio.sleep(delay)


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message) -> None:
    await message.answer("Не знаю такой команды. Список доступных — /help.")


@router.message(F.text)
async def on_text(message: Message) -> None:
    clean = await _accept_text(message, message.text or "")
    if clean is None:
        return

    reply_id = message.reply_to_message.message_id if message.reply_to_message else None
    current = await session.for_reply(reply_id)
    if current is None or not current.last_question:
        await _ingest_note(message, clean)
        return
    await _process_current_text(
        message,
        clean,
    )


@router.callback_query()
async def unavailable_action(callback: CallbackQuery) -> None:
    await callback.answer("Действие недоступно", show_alert=True)
