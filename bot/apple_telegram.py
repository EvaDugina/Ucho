"""Маршрут владельца. На один текст приходится одна независимая проба Лизы."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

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
from .commands import BOT_COMMANDS, set_owner_commands
from .errors import LLMError
from .handlers import cmd_louvre, cmd_pebble, on_louvre_location
from .middleware import AccessMiddleware
from .services import apples, garden_time, garden_weather, louvre, session_messages
from .services.conversation_service import prepare_probe_answer
from .services.telegram_voices import remove_buttons
from .validation import safe_user_text

router = Router()
router.message.outer_middleware(AccessMiddleware())
router.callback_query.outer_middleware(AccessMiddleware())

COMMAND_HELP = "\n".join(f"/{item.command} — {item.description}" for item in BOT_COMMANDS)
INTRO = (
    "На каждую запись Лиза откликается страницей своего дневника.\n\n"
    f"{COMMAND_HELP}\n\n"
    "Погода от https://open-meteo.com/ (CC BY 4.0, https://creativecommons.org/licenses/by/4.0/)."
)


def variant_buttons(current: str, mode: str = "reaction") -> InlineKeyboardMarkup:
    if mode == "poem":
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Ещё", callback_data=apples.ANOTHER),
        ]])
    edition = apples.active_edition()
    moods = edition.moods
    options = [
        InlineKeyboardButton(text=("✓ " if key == current else "") + moods[key][0], callback_data=data)
        for data, key in edition.variants.items() if key
    ]
    auto = InlineKeyboardButton(text=apples.ANOTHER_LABEL, callback_data=apples.ANOTHER)
    return InlineKeyboardMarkup(inline_keyboard=[
        [auto], *(options[i:i+3] for i in range(0, len(options), 3)),
    ])


def _last_entry():
    current = session.get()
    if not current or current.pending_answer_event_id:
        return None
    events = session_log.session_events(current.id)
    if not events:
        return None
    last = events[-1]
    meta = last.get("metadata", {})
    if (last["role"] != "assistant" or meta.get("partial") or meta.get("mode") not in apples.MODES
            or meta.get("lisa_mask") not in apples.MOODS):
        return None
    ids = telegram_ids.ChatMessages.current().message_ids(last)
    if not ids:
        return None
    event = next((e for e in events if e["role"] == "user" and e["event_id"] == meta.get("answer_to")), None)
    if meta["mode"] == "reaction" and not event or meta["mode"] == "weather" and not meta.get("weather"):
        return None
    return ids[-1], last, event


def _new_entry():
    last = _last_entry()
    session.start()
    return last[0] if last else None


async def _write(bot: Bot, *, event=None, mode="reaction", previous=None, old_button=None, chosen=None):
    uid = userctx.current_uid()
    current = session.get()
    active = model_context.experiment.get()
    if old_button:
        await remove_buttons(bot, uid, old_button)
    details = previous["metadata"] if previous else {}
    weather = details.get("weather")
    day_part = details.get("day_part") or (event and event["metadata"].get("day_part"))
    if active and active.is_retry:
        weather = active.turn.get("weather", weather)
        chosen = active.turn.get("disposition", chosen)
        day_part = active.turn.get("day_part", day_part)
    if day_part not in garden_time.PARTS:
        day_part = garden_time.from_weather(weather) or garden_time.current()
    if active:
        active.turn["day_part"] = day_part
    pending = current.pending_voice or {}
    if (event and pending.get("event_id") == event["event_id"]
            and pending.get("lisa_mask") in apples.active_edition().moods):
        chosen = pending["lisa_mask"]

    def save_choice(mask):
        if event and not previous:
            current.pending_voice = {"event_id": event["event_id"], "lisa_mask": mask}
            session.persist_required()

    await request_runtime.start_waiting()
    if mode == "weather" and weather is None:
        try:
            weather = await garden_weather.conditions(louvre.garden())
        except (OSError, ValueError):
            weather = None
        if not weather:
            await request_runtime.finish_waiting()
            await bot.send_message(uid, "Погода недоступна. Повтори /telo позже или выбери /liza.")
            return
    if active and weather:
        active.turn["weather"] = weather
    try:
        result = await apples.generate(mode, day_part=day_part, text=event["text"] if event else "", weather=weather,
                                       exclude=None if chosen else details.get("lisa_mask"),
                                       chosen=chosen, on_choice=save_choice)
    except LLMError as exc:
        if active := model_context.experiment.get():
            active.failed()
        await request_runtime.finish_waiting()
        await bot.send_message(uid, exc.user_message)
        return
    await request_runtime.finish_waiting()
    metadata = {"mode": mode, "lisa_mask": result["mask"], "day_part": day_part}
    if weather:
        metadata["weather"] = weather
    if previous:
        metadata["variant_of"] = details.get("variant_of", previous["event_id"])
    if event:
        metadata["answer_to"] = event["event_id"]
    await session_messages.send_question(
        bot, uid, q_num=previous["q_num"] if previous else vault.next_q_num(),
        plain=True, text=result["text"], metadata=metadata, reply_markup=variant_buttons(result["mask"], mode),
        event_kind="reaction" if event else "miniature", standalone=True,
        reply_to_message_id=telegram_ids.ChatMessages.current().message_id(event) if event else None,
    )
    if previous:
        mid = telegram_ids.ChatMessages.current().message_ids(previous)[-1]
        await remove_buttons(bot, uid, mid)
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


@router.message(Command(*apples.COMMAND_MODES, "mylouvre", "pebble"))
async def command(message: Message, command: CommandObject):
    if command.args:
        await message.answer("Отправь команду отдельно, без дополнительного текста.")
        return

    async def work():
        if command.command == "pebble":
            await cmd_pebble(message)
            return
        if command.command == "mylouvre":
            await cmd_louvre(message, command)
            return
        old = None if active and active.is_retry else _new_entry()
        await _write(message.bot, mode=apples.COMMAND_MODES[command.command], old_button=old)

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work,
                              resume=bool(active and active.is_retry))


router.message.register(on_louvre_location, F.location)


@router.message(F.text.startswith("/"))
async def unknown(message: Message):
    await message.answer("Доступны " + ", ".join(f"/{item.command}" for item in BOT_COMMANDS) + ".")


@router.message(F.text)
async def react(message: Message):
    text, truncated = safe_user_text(message.text)
    if not text or truncated:
        await message.answer("Пришли непустой текст до 10 000 знаков.")
        return

    async def prepare():
        if (active := model_context.experiment.get()) and active.is_retry:
            return active.retry_prepared
        old = _new_entry()
        prepared = prepare_probe_answer(
            text, message_id=message.message_id, at=message.date, event_kind="note",
            # Восстановление возможно даже при сбое до выбора маски.
            metadata={"day_part": garden_time.current()},
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
        )
        prepared["old_button"] = old
        return prepared

    async def work():
        prepared = request_runtime.current().prepared
        await _write(message.bot, event=prepared["event"], old_button=prepared.pop("old_button", None))

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work, prepare=prepare,
                              resume=bool(active and active.is_retry))


@router.callback_query(F.data.in_(apples.VARIANTS))
async def another(callback: CallbackQuery):
    # Право на вариант захватываем под тем же замком, что и новый ввод.
    last = None

    def valid():
        nonlocal last
        last = _last_entry()
        return (last and isinstance(callback.message, Message) and last[0] == callback.message.message_id
                and callback.data in apples.active_edition().variants
                and (last[1]["metadata"]["mode"] != "poem" or callback.data == apples.ANOTHER
                     or isinstance(getattr(active, "edition", None), apples.AppleEdition)))

    async def work():
        _, previous, original = last
        await _write(callback.bot, event=original, mode=previous["metadata"]["mode"],
                     previous=previous, chosen=apples.VARIANTS[callback.data])

    await callback.answer()
    active = model_context.experiment.get()
    await request_runtime.run(callback.bot, userctx.current_uid(), f"callback:{callback.id}", work,
                              guard=valid, resume=bool(active and active.is_retry))


@router.callback_query()
async def stale(callback: CallbackQuery):
    await callback.answer("Эта кнопка уже недоступна.")
