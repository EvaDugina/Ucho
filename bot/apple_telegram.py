"""Личный разговор с Лизой и отдельные инструменты владельца."""
from __future__ import annotations

import logging
import secrets

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import (
    lisa_lines,
    lisa_mode,
    model_context,
    ratelimit,
    request_runtime,
    session,
    session_log,
    userctx,
    vault,
)
from .callbacks import acknowledge, remove_stale
from .commands import (
    BOT_COMMANDS,
    LISA_COMMANDS,
    PUBLIC_COMMANDS,
    delegate_commands,
    update_delegate,
)
from .errors import VaultError
from .middleware import AccessMiddleware
from .owner.access import profile
from .owner.ledger import office, safe
from .private_controls import _button, variant_buttons
from .services import (
    answer_context,
    apples,
    dialogue_memory,
    private_delivery,
    reply_quote,
    session_messages,
)
from .services.conversation_service import prepare_probe_answer
from .services.entrypoints import cmd_pebble, cmd_start
from .services.private_reply import (
    _can_manage,
    _can_write,
    _command_version,
    _last_entry,
    _new_entry,
    _write,
    live_controls,
)
from .services.private_reply import (
    restore_entry as restore_entry,
)
from .services.private_reply import (
    restore_reaction as restore_reaction,
)
from .services.telegram_voices import remove_buttons
from .validation import safe_user_text

log = logging.getLogger(__name__)
router = Router()
router.message.outer_middleware(AccessMiddleware(public_dialogue=True))
router.callback_query.outer_middleware(AccessMiddleware(public_dialogue=True))


def _keyboard(editor):
    # Старая разметка той же реплики тоже может прийти повторно от Telegram.
    token = editor["token"] = secrets.token_hex(6)
    options = []
    for key, label in apples.SOURCES.items():
        custom = editor["overrides"]
        enabled = custom.get(key, key in editor["base"])
        origin = " · студия" if key not in custom else ""
        state = "✓" if enabled else "○"
        options.append(_button(f"{state} {label}{origin}", f"ctx:{key}:{token}"))
    actions = ([_button("Написать", f"ctx:write:{token}")] if editor["initial"] else
               [_button("Сохранить", f"ctx:save:{token}"), _button("Отмена", f"ctx:cancel:{token}")])
    rows = [options[:2], options[2:4], [options[4]], [options[5]], [options[6]], actions]
    if not model_context.experiment.get():
        rows.append([InlineKeyboardButton(text="Open-Meteo", url="https://open-meteo.com/"),
                     InlineKeyboardButton(text="CC BY 4.0", url="https://creativecommons.org/licenses/by/4.0/")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _menu(message, mode, old_button, reply):
    if old_button:
        await remove_buttons(message.bot, message.chat.id, old_button)
    version = _command_version(message.bot, mode)
    if not version:
        return
    record = request_runtime.bot_state(request_runtime.load_state(), message.bot.id)
    editor = dict(**answer_context.editor_state(record, mode), command_version=version, initial=True,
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
        editor = dict(id=mid, **answer_context.editor_state(record, mode), initial=False,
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
    if "overrides" not in editor:
        editor.update(answer_context.editor_state({"sources": {editor["mode"]: editor["sources"]}}, editor["mode"]))
    if action in apples.SOURCES:
        answer_context.toggle(editor, action)
    elif value != "ctx:open" and (editor["initial"] or action not in {"save", "cancel"}):
        return False
    if action in {"save", "cancel"}:
        record.pop("context_editor")
        if action == "save":
            answer_context.remember(record, editor)
            record["context_offer"] = mid
        details = last[1]["metadata"]
        markup = variant_buttons(details["lisa_mask"], details["mode"], offer=record.get("context_offer") == mid)
    else:
        markup = _keyboard(editor)
    await callback.message.edit_reply_markup(reply_markup=markup)
    return True


@router.message(CommandStart())
async def start(message: Message):
    # Просроченная ссылка на группу не запускает личный разговор при отключённых группах.
    if (message.text or "").partition(" ")[2].startswith("g_"):
        return

    # Новое сообщение может отменить приветствие до запуска его задачи.
    # Сам факт знакомства и профиль уже должны быть видны владельцу.
    if service := office(message.bot):
        safe(service.book.private, message.chat.id, 0, "start", at=message.date.timestamp(),
             sender=message.from_user)

    async def work():
        if not model_context.experiment.get() and (grant := profile(message.bot, message.chat.id)):
            await update_delegate(message.bot, message.chat.id, grant)
        await cmd_start(message, owner=_can_manage())
        request_runtime.check()
        if service and service.book.epoch and not _can_manage():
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
    mode = apples.COMMAND_MODES.get(command.command)
    version = _command_version(message.bot, mode) if mode else None
    if command.command != "pebble" and not version:
        return
    if command.args:
        await message.answer(lisa_lines.NO_ARGS.format(command=f"/{command.command}"))
        return

    async def work():
        if command.command == "pebble":
            await cmd_pebble(message)
            if service := office(message.bot):
                safe(service.book.private, message.chat.id, message.message_id, "pebble",
                     at=message.date.timestamp(), sender=message.from_user)
            return
        retry = active and active.is_retry
        old = None if retry else _new_entry()
        if version != _command_version(message.bot, mode):
            return
        record = request_runtime.bot_state(request_runtime.load_state(), message.bot.id)
        reply = answer_context.quote(message)
        if not retry and mode not in record.get("sources", {}) and mode not in record.get("source_overrides", {}):
            await _menu(message, mode, old, reply)
            return
        await _write(message.bot, mode=mode, old_button=old, order=message.message_id, reply=reply,
                     sender=message.from_user)

    active = model_context.experiment.get()
    await request_runtime.run(message.bot, message.chat.id, f"message:{message.message_id}", work,
                              resume=bool(active and active.is_retry))


async def _clean_stale(callback):
    if isinstance(callback.message, Message) and callback.message.message_id != live_controls(callback.bot):
        await remove_stale(callback)


@router.callback_query(F.data.startswith("ctx:"))
async def select_context(callback: CallbackQuery):
    if not isinstance(callback.message, Message):
        return await acknowledge(callback, lisa_lines.STALE)
    active = model_context.experiment.get()
    retry = bool(active and active.is_retry)
    uid = userctx.current_uid()
    key = f"callback:{callback.id}"
    mid = callback.message.message_id
    await acknowledge(callback)
    if callback.data == "ctx:redo":
        await _variant(callback, redo=True)
        return
    if not callback.data.startswith("ctx:write:"):
        if not await request_runtime.edit_controls(callback.bot.id, uid, key, lambda record: _edit(callback, record)):
            await _clean_stale(callback)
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
        if "overrides" not in editor:
            editor.update(answer_context.editor_state({"sources": {editor["mode"]: editor["sources"]}}, editor["mode"]))
        answer_context.remember(record, editor)
        target.update(editor)
        return True

    async def work():
        await _write(callback.bot, mode=target["mode"], order=target["order"], reply=target.get("reply"),
                     sender=callback.from_user)

    if not await request_runtime.run(callback.bot, uid, key, work, claim=claim, resume=retry):
        await _clean_stale(callback)


@router.message(F.text.startswith("/"))
async def unknown(message: Message):
    menu = LISA_COMMANDS if model_context.experiment.get() else BOT_COMMANDS
    commands = menu if _can_manage() else PUBLIC_COMMANDS
    if not model_context.experiment.get() and not _can_manage():
        commands = delegate_commands(profile(message.bot, message.chat.id))
    await message.answer(lisa_lines.UNKNOWN.format(commands=", ".join(f"/{item.command}" for item in commands)))


@router.message(F.text)
async def react(message: Message):
    if private_delivery.addressed(message):
        return await private_delivery.respond(message)
    text, truncated = safe_user_text(message.text)
    if text.startswith("/"):
        await unknown(message)
        return
    if not text or truncated:
        await message.answer(lisa_lines.TOO_LONG if truncated else lisa_lines.EMPTY)
        return

    if not model_context.experiment.get():
        from .services import returns
        if returns.queued(message.bot.id):
            if returns.collect(message.bot, message, live=True):
                if not request_runtime.returning(message.bot.id, message.chat.id):
                    await returns.finish_user(message.bot, message.chat.id)
                return

    # Путь к будущему raw фиксируется вместе с admitting. Иначе после обрыва
    # повреждённую новую сессию невозможно отличить от старого архива.
    input_session = secrets.token_hex(16)

    async def prepare():
        if (active := model_context.experiment.get()) and active.is_retry:
            return active.retry_prepared
        retry = request_runtime.current().retry_event
        old = _new_entry(persist_empty=False)
        session.get().id = retry["session_id"] if retry else input_session
        reply = answer_context.quote(message)
        metadata = {"dialogue": True, "reply": reply}
        if source := reply_quote.source(message, text):
            metadata["quote_input"] = source
        service = office(message.bot)
        guest = service and not _can_manage()
        if guest and service.book.epoch:
            metadata["maintenance"] = service.book.epoch
            metadata["wartime"] = service.book.maintenance_wartime
            service.away.mark_private(message.chat.id)
            retry or session_log.append_required(
                session_id=session.get().id, role="user", kind="note", text=text,
                message_id=message.message_id, at=message.date, metadata=metadata,
                reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
            )
            session.persist_required()
            service.away.collect_private(message)
            return {"maintenance": True}
        pending = safe(service.away.pending, message.chat.id) if guest else None
        if pending and service.book.maintenance_wartime is not None:
            # Дополнение до начала отправки входит в тот же ответ и ту же историю.
            metadata["wartime"] = service.book.maintenance_wartime
            with lisa_mode.using(metadata["wartime"]):
                answer_context.attach_question(message, metadata)
        else:
            answer_context.attach_question(message, metadata)
        prepared = prepare_probe_answer(
            text, message_id=message.message_id, at=message.date, event_kind="note",
            metadata=metadata, raw_event_id=retry["event_id"] if retry else None,
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
        )
        if service:
            safe(service.book.private, message.chat.id, message.message_id, "message",
                 at=message.date.timestamp(), sender=message.from_user)
            if pending:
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
                                  prepare=prepare, resume=bool(active and active.is_retry),
                                  input_session=input_session)
    except VaultError:
        # Ошибка обязательной записи возникает до запуска задачи с генерацией.
        log.exception("failed to save incoming letter uid=%s", message.chat.id)
        if request_runtime.deferring():
            raise
        await message.answer(lisa_lines.SAVE_UNCERTAIN)


@router.callback_query(private_delivery.is_choice)
async def delivery_choice(callback: CallbackQuery):
    async with request_runtime.admission_lock(callback.bot.id, callback.from_user.id):
        if not private_delivery.accept_choice(callback.bot, callback):
            await acknowledge(callback, lisa_lines.STALE)
            return await private_delivery.cleanup_stale(callback)
        await acknowledge(callback)
        await private_delivery.clarify(callback.bot)


@router.callback_query(F.data.in_(apples.VARIANTS))
async def another(callback: CallbackQuery):
    await acknowledge(callback)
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
    if not await request_runtime.run(callback.bot, userctx.current_uid(), f"callback:{callback.id}", work,
                                    claim=valid, resume=bool(active and active.is_retry)):
        await _clean_stale(callback)


@router.callback_query()
async def stale(callback: CallbackQuery):
    await acknowledge(callback, lisa_lines.STALE)
    await _clean_stale(callback)
