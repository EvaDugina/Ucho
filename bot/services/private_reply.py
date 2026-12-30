"""Порядок личного ответа для живого входа, возврата и восстановления."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

from aiogram import Bot

from .. import (
    command_catalog,
    formatting,
    lisa_lines,
    lisa_mode,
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
from ..errors import LLMError
from ..owner.access import profile
from ..owner.ledger import office, safe, track
from ..private_controls import variant_buttons
from . import (
    answer_context,
    apples,
    dialogue_pause,
    private_delivery,
    reply_quote,
    session_messages,
)
from .telegram_voices import remove_buttons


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
    entry = command_catalog.BY_MODE.get(mode)
    command = entry.name if entry else None
    if grant and command and grant.allows(command) and not office(bot).book.epoch:
        return grant.command_versions.get(command, grant.identity)
    return None


def _can_write(bot, mode, saved=None):
    version = _command_version(bot, mode)
    return bool(version and (saved is None or version == saved.get("command_version", "owner")))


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


def _new_entry(*, persist_empty=True):
    last = _last_entry()
    session.start(persist_empty=persist_empty)
    if last and (_can_manage() or last[1]["metadata"].get("command_version")):
        return last[0]


def live_controls(bot):
    """Старый callback того же сообщения не должен погасить обновлённый редактор."""
    record = request_runtime.bot_state(request_runtime.load_state(), bot.id)
    editor = record.get("context_editor")
    if editor and editor["initial"] and record["latest"].get("context_menu") == editor["id"]:
        if _can_write(bot, editor["mode"], editor):
            return editor["id"]
    elif last := _last_entry():
        meta = last[1]["metadata"]
        if _can_write(bot, meta["mode"], meta):
            return last[0]


async def remove_revoked_controls(bot, uid):
    with userctx.user_scope(uid):
        if userctx.user_root().is_symlink() or not userctx.user_root().exists():
            return
        record = request_runtime.bot_state(request_runtime.load_state(), bot.id)
        editor = record.get("context_editor")
        if editor and not _can_write(bot, editor["mode"], editor):
            await remove_buttons(bot, uid, editor["id"])
        elif last := _last_entry():
            meta = last[1]["metadata"]
            if meta.get("command_version") and not _can_write(bot, meta["mode"], meta):
                await remove_buttons(bot, uid, last[0])


def _checkpoint(**fields):
    request_runtime.check()
    request = request_runtime.current()
    state = request_runtime.load_state()
    latest = request_runtime.bot_state(state, request.bot_id)["latest"]
    if latest.get("id") == request.id:
        latest.update(fields)
        request_runtime.save_state(state)


async def _write(bot: Bot, *, started_mode=None, **kwargs):
    mode = kwargs.get("mode", "reaction")
    label = "/" + command_catalog.BY_MODE[mode].name if mode in command_catalog.BY_MODE else "Разговор"
    if kwargs.get("returning") or kwargs.get("offline"):
        label = "Возвращение в личку"
    # Снимок передаётся при восстановлении. Вариант старого ответа получает
    # его данные позже, когда режим новой попытки уже определён.
    if kwargs.get("snapshot") is not None:
        started_mode = kwargs["snapshot"].get("wartime", False)
    async with AsyncExitStack() as stack:
        if not _can_manage() and mode != "reaction":
            if not _can_write(bot, mode):
                return
            await stack.enter_async_context(ratelimit.public(uid=userctx.current_uid()))
            if not _can_write(bot, mode):
                return
        with track(bot, label, _can_manage()), lisa_mode.generation(started_mode):
            return await _compose(bot, **kwargs)


async def _compose(bot: Bot, *, event=None, mode="reaction", previous=None, old_button=None, chosen=None,
                 snapshot=None, redo=False, reply=None, order=None, recover=False, returning=None, offline=None,
                 sender=None):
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
        if details.get("wartime", False) != lisa_mode.current():
            # Прежняя погода, время и реплики остаются. Меняются только блоки
            # образа, которые действительно были переданы для исходного текста.
            data = snapshot["data"]
            snapshot = {**snapshot, "data": {**data, **apples.active_edition().surroundings(data)}}
    sources = snapshot["sources"] if snapshot else answer_context.current(bot.id, mode)
    waiting = "reaction" if mode in apples.DIALOGUE_MODES else mode
    await request_runtime.start_waiting("weather" if mode == "free" and "weather" in sources else waiting)
    if old_button:
        await remove_buttons(bot, uid, old_button)
    series = offline or (service.away.series(returning[1]) + [event] if returning else [])
    if snapshot is None:
        snapshot = await answer_context.capture(
            bot.id, mode, sources, series[0] if series else event, before=root,
            reply=details.get("reply", reply), recover=recover or bool(series),
        )
    snapshot = {**snapshot, "wartime": lisa_mode.current()}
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
        # Пока идёт подготовка, новый снимок и маску можно восстановить из raw.
        # Сам файл синхронизируем. Каталог фиксируется при записи доставки.
        current.dialogue_input = snapshot
        session.persist_required(sync_parent=False)
    else:
        _checkpoint(entry=attempt)

    def save_choice(mask):
        if event and not previous:
            current.pending_voice = {"event_id": event["event_id"], "lisa_mask": mask}
            session.persist_required(sync_parent=False)
        else:
            _checkpoint(entry={**attempt, "chosen": mask})

    text = event["text"] if event else ""
    if dialogue_pause.paused(bot.id, uid):
        return
    try:
        if series:
            from ..owner.maintenance import compact, messages
            text = await compact(messages(series))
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
        if (request := request_runtime.current()) and request.id.startswith("return:"):
            # Единственный исполнитель очереди решает, когда показать окончательный отказ.
            raise
        await request_runtime.finish_waiting()
        if not dialogue_pause.paused(bot.id, uid):
            await bot.send_message(uid, exc.lisa_reply)
        return
    await request_runtime.finish_waiting()
    metadata = {"mode": mode, "lisa_mask": result["mask"], "sources": sources,
                "wartime": lisa_mode.current()}
    if entities := formatting.for_result(result, mode):
        metadata["entities"] = entities
    if event:
        metadata.update(dialogue=True, answer_to=event["event_id"])
        if not series and mode == "reaction" and telegram_ids.ChatMessages.current().message_id(event):
            fragment = reply_quote.select(result.get("quote"), text, event.get("metadata", {}).get("quote_input"))
            if fragment:
                metadata["reply_quote"] = fragment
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
        metadata["context"] = {k: v for k, v in context.items() if k in {"day_part", "time", "weather", *apples.BLOCKS}}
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
        async with request_runtime.admission_lock(bot.id, uid):
            request_runtime.check()
            if dialogue_pause.paused(bot.id, uid):
                return
            if mode != "reaction" and version != _command_version(bot, mode):
                return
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
        if (letter := private_delivery.current(bot.id)) and request and letter["request"] == request.id:
            if offline:
                from .returns import close
                close(bot.id, current.id)
            current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
            session.persist_required()
            if request.superseded or asyncio.current_task().cancelling():
                raise
            if letter["status"] != "sent":
                async with request_runtime.admission_lock(bot.id, uid):
                    request_runtime.check()
                    await private_delivery.clarify(bot)
            # При ошибке записи после подтверждения остаётся полное письмо с ID.
            # Следующий вход или перезапуск восстановит запись, не обращаясь к сети.
            return
        raise
    if offline:
        from .returns import close
        close(bot.id, current.id)
    if service:
        if returning:
            safe(service.book.status, returning[0], "done", sent.message_id)
        safe(service.book.private, uid, sent.message_id, "sent", command="return" if returning else mode,
             size=len(result["text"]), mask=result["mask"], manual_mask=manual)
        if previous:
            safe(service.book.private, uid, sent.message_id, "variant")
        elif not event:
            safe(service.book.private, uid, order or sent.message_id, "command", command=mode, sender=sender)
    current.dialogue_input = snapshot
    if event and current.pending_answer_event_id == event["event_id"]:
        current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
    # При успешной доставке _execute сразу фиксирует итог и каталог пользователя.
    session.persist_required(sync_parent=request_runtime.current() is None)
    if previous:
        mid = telegram_ids.ChatMessages.current().message_ids(previous)[-1]
        await remove_buttons(bot, uid, mid)


async def resume_owner(bot):
    """Единая точка продолжения после запуска и сверки диалога владельца."""
    current = session.get()
    if not (current and session.has_pending(current) and request_runtime.can_recover(
        bot.id, current.pending_answer_event_id,
    )):
        return await restore_entry(bot)
    state = request_runtime.load_state()
    record = request_runtime.bot_state(state, bot.id)
    if not record["latest"]:
        record["latest"] = {
            "id": f"recovery:{current.pending_answer_event_id}", "status": "running",
            "raw_event_id": current.pending_answer_event_id, "session_id": current.id,
        }
        request_runtime.save_state(state)
    await request_runtime.run(
        bot, userctx.current_uid(), record["latest"]["id"], lambda: restore_reaction(bot), resume=True,
    )


async def restore_reaction(bot: Bot, *, public=False):
    uid = userctx.current_uid()
    current = session.get()
    if not current or (not public and not users.is_allowed(uid)):
        return
    source = current.pending_answer_event_id
    if not source or not request_runtime.can_recover(bot.id, source):
        return
    events = session_log.session_events(current.id)
    original = next((e for e in events if e["event_id"] == source and e["role"] == "user"), None)
    if not original or not telegram_ids.ChatMessages.current().owns(original):
        return
    if public and (not original["metadata"].get("dialogue") or original["metadata"].get("maintenance")):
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


async def restore_entry(bot: Bot):
    """Продолжаем только сохранённую попытку, не пересобирая её контекст."""
    uid = userctx.current_uid()
    current = session.get()
    if not current or not users.is_allowed(uid):
        return
    latest = request_runtime.bot_state(request_runtime.load_state(), bot.id)["latest"]
    if latest.get("delivery") or latest.get("id", "").startswith("return:"):
        return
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
