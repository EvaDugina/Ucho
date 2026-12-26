"""Личный разговор с Лизой и отдельные инструменты владельца."""
from __future__ import annotations

import asyncio
import logging
import secrets

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import (
    lisa_lines,
    model_context,
    ratelimit,
    request_runtime,
    session,
    session_log,
    telegram_ids,
    userctx,
    users,
    vault,
)
from .commands import (
    BOT_COMMANDS,
    LISA_COMMANDS,
    PUBLIC_COMMANDS,
    delegate_commands,
    update_delegate,
)
from .errors import LLMError, VaultError
from .handlers import cmd_pebble, cmd_start
from .middleware import AccessMiddleware
from .owner.access import profile
from .owner.ledger import office, safe, track
from .services import answer_context, apples, dialogue_memory, session_messages
from .services.conversation_service import prepare_probe_answer
from .services.telegram_voices import remove_buttons
from .validation import safe_user_text

log = logging.getLogger(__name__)
router = Router()
router.message.outer_middleware(AccessMiddleware(public_dialogue=True))
router.callback_query.outer_middleware(AccessMiddleware(public_dialogue=True))


def _can_manage():
    active = model_context.experiment.get()
    uid = userctx.current_uid()
    if active:
        return uid == active.uid and active.owner
    return users.is_allowed(uid)


def _command_version(bot, mode):
    if _can_manage():
        return "owner"
    if model_context.experiment.get() or mode == "reaction":
        return None
    grant = profile(bot, userctx.current_uid())
    command = {"free": "liza", "weather": "liza", "poem": "poem", "question": "ask"}.get(mode)
    if grant and command and grant.allows(command) and not office(bot).book.epoch:
        return grant.command_versions.get(command, grant.identity)
    return None


def _can_write(bot, mode, saved=None):
    version = _command_version(bot, mode)
    return bool(version and (saved is None or version == saved.get("command_version", "owner")))


def _button(label, value):
    return InlineKeyboardButton(text=label, callback_data=value)


def variant_buttons(current: str, mode: str = "reaction", *, offer=False) -> InlineKeyboardMarkup:
    edition = apples.active_edition()
    poem = mode == "poem" and not model_context.experiment.get()
    options = [] if poem else [
        _button(("✓ " if key == current else "") + edition.moods[key][0], data)
        for data, key in edition.variants.items() if key
    ]
    rows = [[_button("Ещё" if poem else apples.ANOTHER_LABEL, apples.ANOTHER), _button("Контекст", "ctx:open")]]
    if offer:
        rows.insert(0, [_button("Ответить заново", "ctx:redo")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, *(options[i:i+3] for i in range(0, len(options), 3))])


def _keyboard(editor):
    # Старая разметка той же реплики тоже может прийти повторно от Telegram.
    token = editor["token"] = secrets.token_hex(6)
    options = [_button(("✓ " if key in editor["sources"] else "○ ") + label, f"ctx:{key}:{token}")
               for key, label in apples.SOURCES.items()]
    actions = ([_button("Написать", f"ctx:write:{token}")] if editor["initial"] else
               [_button("Сохранить", f"ctx:save:{token}"), _button("Отмена", f"ctx:cancel:{token}")])
    rows = [options[:2], options[2:], actions]
    if not model_context.experiment.get():
        rows.append([InlineKeyboardButton(text="Open-Meteo", url="https://open-meteo.com/"),
                     InlineKeyboardButton(text="CC BY 4.0", url="https://creativecommons.org/licenses/by/4.0/")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _last_entry():
    current = session.get()
    if not current or current.pending_answer_event_id:
        return None
    events = session_log.session_events(current.id)
    if not events:
        return None
    last = next((e for e in reversed(events) if not e["metadata"].get("partial")), None)
    if not last:
        return None
    meta = last.get("metadata", {})
    if (last["role"] != "assistant" or meta.get("partial") or meta.get("mode") not in apples.MODES
            or meta.get("lisa_mask") not in apples.MOODS):
        return None
    ids = telegram_ids.ChatMessages.current().message_ids(last)
    if not ids:
        return None
    event = next((e for e in events if e["role"] == "user" and e["event_id"] == meta.get("answer_to")), None)
    if meta["mode"] == "reaction" and not event:
        return None
    if meta["mode"] == "weather" and not (meta.get("weather") or meta.get("context", {}).get("weather")):
        return None
    return ids[-1], last, event


def _new_entry():
    last = _last_entry() if _can_manage() else None
    session.start()
    return last[0] if last else None


def _checkpoint(**fields):
    request_runtime.check()
    request = request_runtime.current()
    state = request_runtime.load_state()
    latest = request_runtime.bot_state(state, request.bot_id)["latest"]
    if latest.get("id") == request.id:
        latest.update(fields)
        request_runtime.save_state(state)


async def _menu(message, mode, old_button, reply):
    if old_button:
        await remove_buttons(message.bot, message.chat.id, old_button)
    version = _command_version(message.bot, mode)
    if not version:
        return
    editor = dict(mode=mode, command_version=version, sources=answer_context.current(message.bot.id, mode), initial=True,
                  order=message.message_id, reply=reply)
    sent = await message.answer(lisa_lines.CONTEXT[mode], reply_markup=_keyboard(editor))
    request_runtime.check()
    editor["id"] = sent.message_id
    state = request_runtime.load_state()
    record = request_runtime.bot_state(state, message.bot.id)
    record["latest"]["context_menu"] = sent.message_id
    record["context_editor"] = editor
    request_runtime.save_state(state)


def _matches(editor, mid, value):
    parts = value.split(":")
    return editor and editor["id"] == mid and len(parts) == 3 and parts[-1] == editor["token"]


async def _edit(callback, record):
    mid, value = callback.message.message_id, callback.data
    editor = record.get("context_editor")
    last = _last_entry()
    if value == "ctx:open":
        if (editor or not last or mid != last[0]
                or not _can_write(callback.bot, last[1]["metadata"]["mode"], last[1]["metadata"])):
            return False
        mode = answer_context.group(last[1]["metadata"]["mode"])
        editor = dict(id=mid, mode=mode, sources=answer_context.selected(record, mode), initial=False,
                      command_version=last[1]["metadata"].get("command_version", "owner"))
        record["context_editor"] = editor
    elif not _matches(editor, mid, value) or not _can_write(callback.bot, editor["mode"], editor):
        return False
    elif editor["initial"]:
        if record["latest"].get("context_menu") != mid:
            return False
    elif not last or mid != last[0] or answer_context.group(last[1]["metadata"]["mode"]) != editor["mode"]:
        return False
    action = value.split(":")[1]
    if action in apples.SOURCES:
        toggled = set(editor["sources"]) ^ {action}
        editor["sources"] = [k for k in apples.SOURCES if k in toggled]
    elif value != "ctx:open" and (editor["initial"] or action not in {"save", "cancel"}):
        return False
    if action in {"save", "cancel"}:
        record.pop("context_editor")
        if action == "save":
            record.setdefault("sources", {})[editor["mode"]] = editor["sources"]
            record["context_offer"] = mid
        details = last[1]["metadata"]
        markup = variant_buttons(details["lisa_mask"], details["mode"], offer=record.get("context_offer") == mid)
    else:
        markup = _keyboard(editor)
    await callback.message.edit_reply_markup(reply_markup=markup)
    return True


async def _write(bot: Bot, **kwargs):
    mode = kwargs.get("mode", "reaction")
    label = {"free": "/liza", "weather": "/liza", "poem": "/poem", "question": "/ask"}.get(mode, "Разговор")
    if kwargs.get("returning"):
        label = "Возвращение в личку"
    with track(bot, label, _can_manage()):
        if not _can_manage() and mode != "reaction":
            if not _can_write(bot, mode):
                return
            async with ratelimit.public(uid=userctx.current_uid()):
                if _can_write(bot, mode):
                    return await _compose(bot, **kwargs)
                return
        return await _compose(bot, **kwargs)


async def _compose(bot: Bot, *, event=None, mode="reaction", previous=None, old_button=None, chosen=None,
                 snapshot=None, redo=False, reply=None, order=None, recover=False, returning=None):
    uid = userctx.current_uid()
    service = office(bot)
    version = _command_version(bot, mode)
    manual = bool(chosen)
    current = session.get()
    active = model_context.experiment.get()
    details = previous["metadata"] if previous else {}
    root = details.get("variant_of", previous["event_id"]) if previous else None
    mode = answer_context.group(mode)
    if active and active.is_retry:
        chosen = active.turn.get("disposition", chosen)
        snapshot = active.turn.get("answerContext", snapshot)
    if previous and not redo and snapshot is None:
        saved = current.dialogue_input
        if saved and saved["bot_id"] != bot.id:
            return
        snapshot = saved if saved and "sources" in saved else answer_context.legacy(bot.id, details, saved)
    sources = snapshot["sources"] if snapshot else answer_context.current(bot.id, mode)
    waiting = "reaction" if mode == "question" else mode
    await request_runtime.start_waiting("weather" if mode == "free" and "weather" in sources else waiting)
    if old_button:
        await remove_buttons(bot, uid, old_button)
    series = service.away.series(returning[1]) if returning else []
    if snapshot is None:
        snapshot = await answer_context.capture(
            bot.id, mode, sources, series[0] if series else event, before=root,
            reply=details.get("reply", reply), recover=recover or bool(series),
        )
    context = snapshot["data"]
    if mode == "free" and "weather" in context:
        mode = "weather"
    if active:
        active.turn.update(context=context, answerContext=snapshot)
    pending = current.pending_voice or {}
    if (event and pending.get("event_id") == event["event_id"]
            and pending.get("lisa_mask") in apples.active_edition().moods):
        chosen = pending["lisa_mask"]
    order = details.get("order", order)
    attempt = dict(snapshot=snapshot, chosen=chosen, session_id=current.id,
                   previous=previous["event_id"] if previous else None, order=order, redo=redo)
    if event and not previous:
        current.dialogue_input = snapshot
        session.persist_required()
    else:
        _checkpoint(entry=attempt)

    def save_choice(mask):
        if event and not previous:
            current.pending_voice = {"event_id": event["event_id"], "lisa_mask": mask}
            session.persist_required()
        else:
            _checkpoint(entry={**attempt, "chosen": mask})

    text = event["text"] if event else ""
    try:
        if series:
            from .owner.maintenance import compact, messages
            text = await compact(messages(series + [event]))
        result = await apples.generate(mode, text=text, context=context,
                                       exclude=None if chosen or redo else details.get("lisa_mask"),
                                       chosen=chosen, on_choice=save_choice,
                                       **({"returning": "dm"} if series else {}))
    except LLMError as exc:
        if returning:
            safe(service.away.state, returning[0], "merging", "failed")
        if request_runtime.current():
            request_runtime.current().failed = True
        if active:
            active.failed()
        await request_runtime.finish_waiting()
        await bot.send_message(uid, exc.lisa_reply)
        return
    await request_runtime.finish_waiting()
    metadata = {"mode": mode, "lisa_mask": result["mask"], "sources": sources}
    if event:
        metadata.update(dialogue=True, answer_to=event["event_id"])
    else:
        metadata["order"] = order
        if context.get("reply"):
            metadata["reply"] = context["reply"]
    if previous:
        metadata["variant_of"] = root
    if "day_part" in context:
        metadata["day_part"] = context["day_part"]
    # Только окружение, без копий личной истории и извлечённых фактов.
    if not event:
        metadata["context"] = {k: v for k, v in context.items() if k in {"day_part", "time", "weather", "place"}}
    kind = "reaction" if event else "question" if mode == "question" else "miniature"
    if service and service.book.epoch and not _can_manage():
        return
    if mode != "reaction":
        if not version or version != _command_version(bot, mode):
            return
        if version != "owner":
            metadata["command_version"] = version
    if returning and not service.away.state(returning[0], "merging", "sending"):
        return
    try:
        sent = await session_messages.send_question(
            bot, uid, q_num=previous["q_num"] if previous else vault.next_q_num(),
            plain=True, text=result["text"], metadata=metadata,
            reply_markup=variant_buttons(result["mask"], mode) if _can_write(bot, mode) else None,
            event_kind=kind, standalone=True,
            reply_to_message_id=telegram_ids.ChatMessages.current().message_id(event) if event else None,
        )
    except (Exception, asyncio.CancelledError):
        # Telegram мог принять часть ответа до обрыва связи.
        if request := request_runtime.current():
            request.failure_message = lisa_lines.DELIVERY_UNCERTAIN
        if returning:
            safe(service.away.state, returning[0], "sending", "unknown")
        raise
    if service:
        if returning:
            safe(service.book.status, returning[0], "done", sent.message_id)
        safe(service.book.private, uid, sent.message_id, "sent", command="return" if returning else mode,
             size=len(result["text"]), mask=result["mask"], manual_mask=manual)
        if previous:
            safe(service.book.private, uid, sent.message_id, "variant")
        elif not event:
            safe(service.book.private, uid, order or sent.message_id, "command", command=mode)
    current.dialogue_input = snapshot
    if event and current.pending_answer_event_id == event["event_id"]:
        current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
    session.persist_required()
    if previous:
        mid = telegram_ids.ChatMessages.current().message_ids(previous)[-1]
        await remove_buttons(bot, uid, mid)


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
    if not original or not telegram_ids.ChatMessages.current().owns(original):
        return
    # После отправки процесс мог завершиться до сброса pending.
    if any(e["metadata"].get("answer_to") == source and not e["metadata"].get("partial") for e in events):
        current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
        session.persist_required()
        return
    request_runtime.mark_raw(original)
    saved = current.dialogue_input
    if saved and saved["bot_id"] != bot.id:
        return
    if saved and "sources" not in saved:
        saved = answer_context.legacy(bot.id, {"mode": "reaction", **original["metadata"]}, saved)
    await _write(bot, event=original, snapshot=saved, recover=True)


@router.message(CommandStart())
async def start(message: Message):
    # Просроченная ссылка на группу не запускает личный разговор при отключённых группах.
    if (message.text or "").partition(" ")[2].startswith("g_"):
        return

    async def work():
        if not model_context.experiment.get() and (grant := profile(message.bot, message.chat.id)):
            await update_delegate(message.bot, message.chat.id, grant)
        await cmd_start(message, owner=_can_manage())
        request_runtime.check()
        if service := office(message.bot):
            safe(service.book.private, message.chat.id, 0, "start", at=message.date.timestamp())
            if service.book.epoch and not _can_manage():
                service.away.collect_private(message, start=True)
                return
        old = _new_entry()
        if old:
            await remove_buttons(message.bot, message.chat.id, old)
        question = dialogue_memory.greeting(message.bot.id, apples.active_edition())
        sent = await session_messages.send_question(
            message.bot, message.chat.id, q_num=vault.next_q_num(), text=question,
            plain=True, standalone=True, event_kind="greeting",
            metadata={"dialogue": True, "order": message.message_id},
        )
        if service:
            safe(service.book.private, message.chat.id, sent.message_id, "sent", command="first",
                 size=len(question))

    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work)


@router.message(Command(*apples.COMMAND_MODES, "pebble"))
async def command(message: Message, command: CommandObject):
    if command.command != "pebble" and not _can_write(message.bot, apples.COMMAND_MODES[command.command]):
        return
    if command.args:
        await message.answer(lisa_lines.NO_ARGS.format(command=f"/{command.command}"))
        return

    async def work():
        if command.command == "pebble":
            await cmd_pebble(message)
            if service := office(message.bot):
                safe(service.book.private, message.chat.id, message.message_id, "pebble",
                     at=message.date.timestamp())
            return
        retry = active and active.is_retry
        old = None if retry else _new_entry()
        mode = apples.COMMAND_MODES[command.command]
        record = request_runtime.bot_state(request_runtime.load_state(), message.bot.id)
        reply = answer_context.quote(message)
        if not retry and mode not in record.get("sources", {}):
            await _menu(message, mode, old, reply)
            return
        await _write(message.bot, mode=mode, old_button=old, order=message.message_id, reply=reply)

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work,
                              resume=bool(active and active.is_retry))


@router.callback_query(F.data.startswith("ctx:"))
async def select_context(callback: CallbackQuery):
    if not isinstance(callback.message, Message):
        return
    active = model_context.experiment.get()
    retry = bool(active and active.is_retry)
    uid = userctx.current_uid()
    key = f"callback:{callback.id}"
    mid = callback.message.message_id
    await callback.answer()
    if callback.data == "ctx:redo":
        await _variant(callback, redo=True)
        return
    if not callback.data.startswith("ctx:write:"):
        await request_runtime.edit_controls(callback.bot.id, uid, key, lambda record: _edit(callback, record))
        return
    target = {}

    def claim(record):
        if retry:
            if record["latest"].get("id") != key or "answerContext" not in active.turn:
                return False
            target.update(mode=active.turn["answerContext"]["mode"], order=record["latest"]["entry"]["order"])
            return True
        editor = record.get("context_editor")
        if (not _matches(editor, mid, callback.data) or not _can_write(callback.bot, editor["mode"], editor) or not editor["initial"]
                or record["latest"].get("context_menu") != mid):
            return False
        record.setdefault("sources", {})[editor["mode"]] = editor["sources"]
        target.update(editor)
        return True

    async def work():
        await _write(callback.bot, mode=target["mode"], order=target["order"], reply=target.get("reply"))

    await request_runtime.run(callback.bot, uid, key, work, claim=claim, resume=retry)


async def restore_entry(bot: Bot):
    """Продолжаем только сохранённую попытку, не пересобирая её контекст."""
    uid = userctx.current_uid()
    current = session.get()
    if not current or not users.is_allowed(uid):
        return
    latest = request_runtime.bot_state(request_runtime.load_state(), bot.id)["latest"]
    entry = latest.get("entry")
    if not entry or entry["session_id"] != current.id or latest["status"] not in {"running", "interrupted", "failed"}:
        return
    last = _last_entry()
    if (last[1]["event_id"] if last else None) != entry.get("previous"):
        return
    snapshot = entry.get("snapshot")
    if snapshot is None:
        snapshot = answer_context.legacy(bot.id, {"mode": "free", "context": entry["context"]}, None)

    async def work():
        await _write(bot, mode=snapshot["mode"], snapshot=snapshot, chosen=entry["chosen"],
                     order=entry.get("order"), redo=entry.get("redo", False),
                     previous=last[1] if last else None, event=last[2] if last else None)

    await request_runtime.run(bot, uid, latest["id"], work, resume=True)


@router.message(F.text.startswith("/"))
async def unknown(message: Message):
    menu = LISA_COMMANDS if model_context.experiment.get() else BOT_COMMANDS
    commands = menu if _can_manage() else PUBLIC_COMMANDS
    if not model_context.experiment.get() and not _can_manage():
        commands = delegate_commands(profile(message.bot, message.chat.id))
    await message.answer(lisa_lines.UNKNOWN.format(commands=", ".join(f"/{item.command}" for item in commands)))


@router.message(F.text)
async def react(message: Message):
    text, truncated = safe_user_text(message.text)
    if text.startswith("/"):
        await unknown(message)
        return
    if not text or truncated:
        await message.answer(lisa_lines.TOO_LONG if truncated else lisa_lines.EMPTY)
        return

    async def prepare():
        if (active := model_context.experiment.get()) and active.is_retry:
            return active.retry_prepared
        old = _new_entry()
        reply = answer_context.quote(message)
        metadata = {"dialogue": True, "reply": reply}
        service = office(message.bot)
        guest = service and not _can_manage()
        if guest and service.book.epoch:
            metadata["maintenance"] = service.book.epoch
            service.away.mark_private(message.chat.id)
            session_log.append_required(
                session_id=session.get().id, role="user", kind="note", text=text,
                message_id=message.message_id, at=message.date, metadata=metadata,
                reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
            )
            service.away.collect_private(message)
            return {"maintenance": True}
        if _can_write(message.bot, "question"):
            # Сохраняем связь в том же событии, что и ответ. Даже при отмене
            # генерации следующий текст уже не займёт место этого ответа.
            original = message.reply_to_message
            if not original or (reply and reply["role"] == "assistant"):
                question = dialogue_memory.question_for(message.bot.id, original.message_id if original else None)
                if question:
                    metadata["ask_event_id"] = question["event_id"]
                    metadata["reply"] = reply or {"role": "assistant", "text": question["text"]}
        prepared = prepare_probe_answer(
            text, message_id=message.message_id, at=message.date, event_kind="note",
            metadata=metadata,
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
        )
        if service:
            safe(service.book.private, message.chat.id, message.message_id, "message", at=message.date.timestamp())
            if guest and (pending := safe(service.away.pending, message.chat.id)):
                service.book.status(pending[0], "merging")
                prepared["returning"] = pending
        prepared["old_button"] = old
        return prepared

    async def work():
        prepared = request_runtime.current().prepared
        if prepared.get("maintenance"):
            return
        kwargs = dict(event=prepared["event"], old_button=prepared.pop("old_button", None))
        if prepared.get("returning"):
            kwargs["returning"] = prepared["returning"]
        if _can_manage() or (active and not getattr(active.chat, "phone", False)):
            await _write(message.bot, **kwargs)
        else:
            # После записи raw показываем находку и на время очереди.
            # Повторный start_waiting в _write оставит её у того же запроса.
            await request_runtime.start_waiting("reaction")
            async with ratelimit.public(uid=message.chat.id):
                await _write(message.bot, **kwargs)

    active = model_context.experiment.get()
    try:
        await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work,
                                  prepare=prepare, resume=bool(active and active.is_retry))
    except VaultError:
        # Ошибка обязательной записи возникает до запуска задачи с генерацией.
        log.exception("failed to save incoming letter uid=%s", message.chat.id)
        await message.answer(lisa_lines.SAVE_UNCERTAIN)


@router.callback_query(F.data.in_(apples.VARIANTS))
async def another(callback: CallbackQuery):
    await callback.answer()
    await _variant(callback)


async def _variant(callback, *, redo=False):
    # Право на вариант захватываем под тем же замком, что и новый ввод.
    last = None

    def valid(record):
        nonlocal last
        if record.get("context_editor") and not (active and active.is_retry):
            return False
        last = _last_entry()
        return (last and _can_write(callback.bot, last[1]["metadata"]["mode"], last[1]["metadata"])
                and isinstance(callback.message, Message) and last[0] == callback.message.message_id
                and ((redo and record.get("context_offer") == last[0])
                     or (not redo and callback.data in apples.active_edition().variants))
                and (last[1]["metadata"]["mode"] != "poem" or redo or callback.data == apples.ANOTHER
                     or isinstance(getattr(active, "edition", None), apples.AppleEdition)))

    async def work():
        _, previous, original = last
        await _write(callback.bot, event=original, mode=previous["metadata"]["mode"],
                     previous=previous, redo=redo, chosen=None if redo else apples.VARIANTS[callback.data])

    active = model_context.experiment.get()
    await request_runtime.run(callback.bot, userctx.current_uid(), f"callback:{callback.id}", work,
                              claim=valid, resume=bool(active and active.is_retry))


@router.callback_query()
async def stale(callback: CallbackQuery):
    await callback.answer(lisa_lines.STALE)
