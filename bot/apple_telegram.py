"""Маршрут владельца. На один текст приходится одна независимая проба Лизы."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from . import (
    model_context,
    request_runtime,
    session,
    session_log,
    telegram_ids,
    userctx,
    users,
    vault,
)
from .commands import set_owner_commands
from .errors import LLMError
from .handlers import cmd_louvre, on_louvre_location
from .middleware import AccessMiddleware
from .services import apples, garden_weather, louvre, session_messages
from .services.conversation_service import prepare_probe_answer
from .validation import safe_user_text

router = Router()
router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())

INTRO = (
    "На каждую запись Лиза откликается страницей своего дневника.\n\n"
    "/liza — свободная запись\n/telo — запись по погоде\n/mylouvre — выбрать место на карте\n\n"
    "Погода от https://open-meteo.com/ (CC BY 4.0, https://creativecommons.org/licenses/by/4.0/)."
)


async def _write(bot: Bot, *, event=None, mode="reaction"):
    uid = userctx.current_uid()
    weather = None
    await request_runtime.start_waiting()
    if mode == "weather":
        try:
            weather = await garden_weather.conditions(louvre.garden())
        except (OSError, ValueError):
            weather = None
        if not weather:
            await request_runtime.finish_waiting()
            await bot.send_message(uid, "Погода недоступна. Повтори /telo позже или выбери /liza.")
            return
    try:
        result = await apples.generate(mode, text=event["text"] if event else "", weather=weather)
    except LLMError as exc:
        if active := model_context.experiment.get():
            active.failed()
        await request_runtime.finish_waiting()
        await bot.send_message(uid, exc.user_message)
        return
    await request_runtime.finish_waiting()
    metadata = {"mode": mode}
    if event:
        metadata["answer_to"] = event["event_id"]
    await session_messages.send_question(
        bot, uid, q_num=vault.next_q_num(), plain=True, text=result["text"], metadata=metadata,
        event_kind="reaction" if event else "miniature", standalone=True,
        reply_to_message_id=telegram_ids.ChatMessages.current().message_id(event) if event else None,
    )
    current = session.get()
    if event and current.pending_answer_event_id == event["event_id"]:
        current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
        session.persist_required()


async def restore_reaction(bot: Bot):
    uid = userctx.current_uid()
    current = session.get()
    if not current or not users.is_allowed(uid):
        return
    source = current.pending_answer_event_id
    if not source or not request_runtime.can_recover(bot.id, source):
        return
    events = session_log.session_events(current.id)
    original = next((e for e in events if e["event_id"] == source and e["role"] == "user"), None)
    if not original:
        return
    # После отправки процесс мог завершиться до сброса pending.
    if any(e["metadata"].get("answer_to") == source and not e["metadata"].get("partial") for e in events):
        current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
        session.persist_required()
        return
    request_runtime.mark_raw(original)
    await _write(bot, event=original)


@router.message(CommandStart())
async def start(message: Message):
    async def work():
        await set_owner_commands(message.bot)
        await message.answer(INTRO, disable_web_page_preview=True)
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work)


@router.message(Command("liza", "telo", "mylouvre"))
async def command(message: Message, command: CommandObject):
    if command.args:
        await message.answer("Отправь команду отдельно, без дополнительного текста.")
        return

    async def work():
        if command.command == "mylouvre":
            await cmd_louvre(message, command)
            return
        if not session.get():
            session.start()
        await _write(message.bot, mode="free" if command.command == "liza" else "weather")

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work,
                              resume=bool(active and active.is_retry))


router.message.register(on_louvre_location, F.location)


@router.message(F.text.startswith("/"))
async def unknown(message: Message):
    await message.answer("Доступны /liza, /telo и /mylouvre.")


@router.message(F.text)
async def react(message: Message):
    text, truncated = safe_user_text(message.text)
    if not text or truncated:
        await message.answer("Пришли непустой текст до 10 000 знаков.")
        return

    async def prepare():
        if (active := model_context.experiment.get()) and active.is_retry:
            return active.retry_prepared
        session.start()
        return prepare_probe_answer(
            text, message_id=message.message_id, at=message.date, event_kind="note",
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
        )

    async def work():
        await _write(message.bot, event=request_runtime.current().prepared["event"])

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work, prepare=prepare,
                              resume=bool(active and active.is_retry))


@router.callback_query()
async def stale(callback: CallbackQuery):
    await callback.answer("Эта кнопка уже недоступна.")
