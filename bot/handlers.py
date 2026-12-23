"""Telegram-команды и диалог бота «Яблонная» с записью текста до анализа.

Здесь намеренно нет графа, доменных профилей и legacy-команд. Любой принятый
пользовательский текст проходит единый путь: session-log → mood → personality.
"""
from __future__ import annotations

import asyncio
import html
import logging
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from . import (
    model_context,
    request_runtime,
    session,
    session_log,
    userctx,
    vault,
)
from .commands import STUDIO_COMMANDS, set_owner_commands
from .config import DOMAINS
from .errors import LLMError, LLMFormatError, VaultError
from .llm import ask_next
from .middleware import AccessMiddleware
from .request_middleware import RequestMiddleware
from .services import (
    conversation_service,
    deletion_service,
    diary_delivery,
    louvre,
    note_service,
    session_messages,
    start_caption,
    telegram_books,
    telegram_voices,
    voice_service,
)
from .validation import MAX_USER_TEXT, safe_user_text

log = logging.getLogger(__name__)
router = Router()
router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())
router.message.middleware(RequestMiddleware())
router.callback_query.middleware(RequestMiddleware())

LETA_CHAT_PURGE_DELAY_SECONDS = 0.08
PENDING_ANALYSIS_MESSAGE = (
    "Не удалось завершить анализ. Сообщение сохранено и будет обработано после "
    "восстановления связи с LLM."
)


async def _answer_llm_failure(message: Message, exc: LLMError, *, pending=False) -> None:
    if active := model_context.experiment.get():
        active.failed()
    await request_runtime.finish_waiting()
    text = exc.user_message
    if pending and not exc.billing and not active:
        text = (text + " Запись сохранена.") if isinstance(exc, LLMFormatError) else PENDING_ANALYSIS_MESSAGE
    await message.answer(text)


async def _answer_callback_llm_failure(callback: CallbackQuery, exc: LLMError) -> None:
    if active := model_context.experiment.get():
        active.failed()
    await request_runtime.finish_waiting()
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    await callback.bot.send_message(chat_id, exc.user_message)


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
    await request_runtime.finish_waiting()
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
    current = session.get()
    if current is not None and current.pending_answer_event_id == payload.raw_event_id:
        current.pending_answer = None
        current.pending_answer_event_id = None
        session.persist_required()


async def _accept_text(message: Message, raw: str) -> str | None:
    clean, truncated = safe_user_text(raw)
    if not clean:
        await message.answer("Пустой ответ. Напиши хоть что-то.")
        return None
    if truncated:
        vault.append_log("warn", "user_text_truncated", f"len={len(raw)}>{MAX_USER_TEXT}")
        await message.answer(f"⚠ Ответ длиннее {MAX_USER_TEXT} символов — хвост обрезан.")
    return clean


async def prepare_text_request(message: Message, clean: str) -> dict:
    reply_id = message.reply_to_message.message_id if message.reply_to_message else None
    current = await session.for_reply(reply_id)
    async with session.lock_for(userctx.current_uid()):
        is_note = current is None or not current.last_question
        old_button = telegram_voices.button_id() if model_context.minimal() else None
        if is_note and (not model_context.minimal() or current is None):
            current = session.start(domain="everyday")
        prepared = conversation_service.prepare_probe_answer(
            clean, message_id=message.message_id, at=message.date,
            reply_to_message_id=reply_id,
            question="(свободная заметка)" if is_note else current.last_question,
            event_kind="note" if is_note else "answer",
            metadata={"source": "plain_text"} if is_note else None,
        )
        if old_button:
            await telegram_voices.remove_buttons(message.bot, message.chat.id, old_button)
        return prepared


async def _process_current_text(
    message: Message, clean: str, *, event_kind: str = "answer", metadata: dict | None = None,
) -> None:
    prepared = request_runtime.current().prepared if request_runtime.current() else {}
    event = prepared.get("event", {})
    try:
        async with session.lock_for(userctx.current_uid()):
            payload = await conversation_service.process_probe_answer(
                clean, message_id=message.message_id, at=message.date,
                reply_to_message_id=(message.reply_to_message.message_id if message.reply_to_message else None),
                event_kind=event.get("kind", event_kind), metadata=event.get("metadata", metadata),
                raw_event_id=event.get("event_id"), question=prepared.get("question"),
                domain_hint=prepared.get("domain"), q_num=prepared.get("q_num"),
            )
            if payload is not None:
                await _send_payload(message.bot, message.chat.id, payload)
    except LLMError as exc:
        await _answer_llm_failure(message, exc, pending=True)


async def _ingest_note(message: Message, clean: str) -> None:
    try:
        async with session.lock_for(userctx.current_uid()):
            payload = await note_service.ingest_note(clean, at=message.date, message_id=message.message_id)
            if payload is not None:
                await _send_payload(message.bot, message.chat.id, payload)
    except LLMError as exc:
        await _answer_llm_failure(message, exc, pending=True)

async def _generate_question(
    bot: Bot,
    chat_id: int,
    *,
    domain: str | None,
    hint: str | None = None,
) -> None:
    uid = userctx.current_uid()
    async with session.lock_for(uid):
        await request_runtime.start_waiting()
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
        request_runtime.check()
        selected_domain = result["domain"]
        question = result["question"]
        current = session.start(domain=selected_domain)
        q_num = vault.next_q_num()
        await request_runtime.finish_waiting()
        await session_messages.send_question(
            bot,
            chat_id,
            q_num=q_num,
            domain=selected_domain,
            text=question,
            metadata={"source": "ask", "topic": selected_domain, "voice": decision},
        )
        current.main_question = question
        session.persist_required()


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    try:
        await set_owner_commands(message.bot)
    except Exception:
        log.exception("failed to set commands after /start")
    request_runtime.check()
    number, caption = start_caption.choose(message.bot.id)
    await message.answer_photo(
        photo=FSInputFile(Path(__file__).parent / "assets" / "start-mirror.jpg"),
        has_spoiler=True,
        caption=caption,
        parse_mode=None,
        caption_entities=[session_messages.pre_entity(caption)],
    )
    start_caption.remember(message.bot.id, number)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    commands = "\n".join(f"/{item.command} — {item.description}" for item in STUDIO_COMMANDS)
    await message.answer(
        f"Для записи в дневнике просто пришли текст.\n\n{commands}\n\n"
        "Погода для миниатюр — https://open-meteo.com/ (CC BY 4.0, "
        "https://creativecommons.org/licenses/by/4.0/).",
        disable_web_page_preview=True,
    )


@router.message(Command("mylouvre", "whereismylouvre"))
async def cmd_louvre(message: Message, command: CommandObject) -> None:
    if model_context.experiment.get() is not None:
        await message.answer(
            "В студии мой сад в центре Санкт-Петербурга. В Telegram можно выбрать место "
            "через /mylouvre и посмотреть его на карте через /whereismylouvre."
        )
        return
    if command.command == "whereismylouvre":
        try:
            point = louvre.garden()
        except (OSError, ValueError):
            await message.answer("Не смогла прочитать место сада. Выбери его заново через /mylouvre.")
            return
        try:
            await message.answer_location(latitude=point.latitude, longitude=point.longitude)
        except TelegramAPIError:
            # Не передаём исключение с данными карты в общий лог ошибок.
            await message.answer("Не смогла отправить карту. Попробуй позже.")
        return
    await message.answer(
        "Где будет мой сад? В течение 10 минут отправь свою геопозицию кнопкой "
        "или выбери точку на карте через скрепку. Для погоды я передам "
        '<a href="https://open-meteo.com/">Open-Meteo</a> '
        '(<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>) '
        "координаты, округлённые до сотой градуса.",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Отправить геопозицию", request_location=True)]],
            resize_keyboard=True, one_time_keyboard=True,
        ),
    )
    louvre.begin_selection(message.bot.id, message.message_id)


@router.message(F.location)
async def on_louvre_location(message: Message) -> None:
    location = message.location
    try:
        point = louvre.Point(latitude=location.latitude, longitude=location.longitude)
        saved = louvre.select(message.bot.id, message.message_id, point)
    except (OSError, ValueError, VaultError):
        text = "Не смогла сохранить место сада. Попробуй ещё раз через /mylouvre."
    else:
        if saved is None:
            return
        text = "Теперь мой сад здесь" if saved else "Сначала выбери место для сада через /mylouvre."
    await message.answer(text, reply_markup=ReplyKeyboardRemove())


@router.message(Command("pebble"))
async def cmd_pebble(message: Message) -> None:
    await message.answer("Больно.")


@router.message(Command("telo", "mirror"))
async def cmd_manual_reply(message: Message, command: CommandObject) -> None:
    try:
        await diary_delivery.send_manual_reply(
            message.bot, message.chat.id, message.message_id,
            kind="margins" if command.command == "telo" else "mirror",
        )
    except LLMError as exc:
        await _answer_llm_failure(message, exc)


@router.message(Command("ask"))
async def cmd_ask(message: Message, command: CommandObject) -> None:
    argument = (command.args or "").strip()
    if not argument:
        sent = await message.answer("Выбери тему:", reply_markup=_ask_keyboard())
        if request_runtime.current() is not None:
            state = request_runtime.load_state()
            request_runtime.bot_state(state, message.bot.id)["ask_menu_id"] = sent.message_id
            request_runtime.save_state(state)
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
    try:
        await _generate_question(message.bot, message.chat.id, domain=domain, hint=hint)
    except LLMError as exc:
        log.warning("ask unavailable")
        await _answer_llm_failure(message, exc)


@router.callback_query(F.data.startswith("ask:"))
async def cb_ask_domain(callback: CallbackQuery) -> None:
    value = (callback.data or "").split(":", 1)[1]
    if value != "any" and value not in DOMAINS:
        await callback.answer("Неизвестная тема", show_alert=True)
        return
    await callback.answer()
    try:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        await _generate_question(
            callback.bot,
            chat_id,
            domain=None if value == "any" else value,
        )
        if callback.message:
            if request_runtime.current() is not None:
                state = request_runtime.load_state()
                request_runtime.bot_state(state, callback.bot.id)["ask_menu_id"] = None
                request_runtime.save_state(state)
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


@router.message(Command("leta"))
async def cmd_leta(message: Message, command: CommandObject) -> None:
    uid = int(userctx.current_uid() or 0)
    expected = deletion_service.confirmation_args(uid)
    if (command.args or "").strip() != expected:
        await message.answer(
            "Это удалит записи дневника, наблюдения, профиль, место сада и историю рассылок. "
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
    experiment = model_context.experiment.get()
    if experiment:
        experiment.chat.clear(experiment.turn)
    else:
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


async def _minimal_telegram(_):
    return model_context.minimal()


@router.message(Command("cleancontext"), _minimal_telegram)
async def cmd_cleancontext(message: Message) -> None:
    await message.answer("Начнём сначала.")


@router.message(Command("dnevnik", "collection"), _minimal_telegram)
async def cmd_book(message: Message, command: CommandObject) -> None:
    try:
        await telegram_books.open_book(message, command.command)
    except LLMError as exc:
        await _answer_llm_failure(message, exc)


@router.callback_query(F.data.startswith("book:"), _minimal_telegram)
async def cb_book(callback: CallbackQuery) -> None:
    await telegram_books.navigate(callback)


@router.callback_query(F.data.startswith("voice:"), _minimal_telegram)
async def cb_voice(callback: CallbackQuery) -> None:
    try:
        await telegram_voices.regenerate(callback)
    except LLMError as exc:
        await _answer_callback_llm_failure(callback, exc)


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message) -> None:
    await message.answer("Не знаю такой команды. Список доступных — /help.")


@router.message(F.text)
async def on_text(message: Message) -> None:
    clean = await _accept_text(message, message.text or "")
    if clean is None:
        return
    if request_runtime.current() is not None and request_runtime.current().prepared:
        await _process_current_text(message, clean)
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
