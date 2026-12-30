"""Один период недоступности на бота и личку. В состоянии храним только ссылки."""
import asyncio
import logging
import time
from uuid import uuid4

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import Message

from .. import lisa_mode, ratelimit, session, session_log, userctx, users, vault
from .. import request_runtime as requests
from ..errors import LLMError
from ..middleware import is_private_user_chat
from ..owner.ledger import office, safe
from ..owner.war import dialogue_text, hold_offline, pending_input
from ..repositories import request_state as journal
from ..validation import safe_user_text
from . import answer_context, dialogue_pause, waiting_messages

log = logging.getLogger(__name__)
RETRY_SECONDS = 2.0


def users_with_state():
    for path in (userctx.system_root() / "users").glob("*/_request.json"):
        if path.parent.name.isdecimal() and not path.parent.is_symlink() and not path.is_symlink():
            yield int(path.parent.name)


def collect(bot, message, *, reviewed=False, live=False):
    """True, если решение принято. Неизвестные команды также не попадают в память."""
    uid = message.chat.id
    if not (message.from_user and not message.from_user.is_bot and
            message.from_user.id == uid and is_private_user_chat(message, uid)):
        return True
    if not reviewed and dialogue_pause.intercept(bot, message, offline=True):
        return True
    service = office(bot)
    text, truncated = safe_user_text(message.text or "")
    with userctx.user_scope(uid):
        if userctx.user_root().is_symlink():
            return True
        if not userctx.user_root().exists():
            vault.ensure_layout()
        state = journal.load_state()
        record = journal.bot_state(state, bot.id)
        mid = message.message_id
        identity = f"message:{mid}"
        if journal._seen(record, bot.id, identity):
            return True
        if service and service.ui.store and service.ui.store.is_service(uid, mid):
            return True
        parent = message.reply_to_message
        if not text.startswith("/"):
            if parent and parent.message_id == record.get("delivery_prompt"):
                from .private_delivery import accept_reply
                accept_reply(message, record)
                record["seen"].append(identity)
                journal.save_state(state)
                return True
            if parent and service and service.ui.store and service.ui.store.is_service(uid, parent.message_id):
                step = pending_input(bot.id, uid)
                if not step or step["material"] or parent.message_id != step["prompt"]:
                    return True
            if (message.text or message.forward_origin) and hold_offline(bot.id, message):
                if service:
                    service.ui.store.remember_service(uid, mid)
                return True
            if not text or truncated:
                return True
            if not reviewed and service and service.book.epoch and not users.is_allowed(uid):
                return False  # ручное отсутствие имеет собственную очередь
        _enqueue(bot, message, text, state, live=live, reviewed=reviewed)
    return True


def accept_war(bot, uid, key):
    """Переносим только конкретный сохранённый материал по принятому решению."""
    saved = pending_input(bot.id, uid)
    if (not saved or saved["step"] != "dialogue" or saved["key"] != key
            or uid != userctx.current_uid() or dialogue_pause.paused(bot.id, uid)):
        raise ValueError("invalid dialogue handoff")
    message = Message.model_validate(saved["material"]["message"], context={"bot": bot})
    text = dialogue_text(message.text)
    if (message.message_id != saved["origin"] or not is_private_user_chat(message, uid)
            or not message.from_user or message.from_user.id != uid or message.from_user.is_bot
            or not text):
        raise ValueError("invalid dialogue material")
    state = journal.load_state()
    record = journal.bot_state(state, bot.id)
    if not journal._seen(record, bot.id, f"message:{message.message_id}"):
        _enqueue(bot, message, text, state, live=True)


def _recover_writing(record, bot_id):
    """Восстанавливаем запись даже без повторной выдачи исходного update."""
    batch = record.get("backlog")
    if not batch or "writing" not in batch:
        return
    mid = batch.pop("writing")
    sid = batch["sid"]
    identity = f"message:{mid}"
    rows = [row for row in session_log.iter_events(strict=True, sessions={sid})
            if row["session_id"] == sid and row.get("telegram_bot_id") == bot_id
            and row["role"] == "user" and row.get("telegram_message_id") == mid]
    if len(rows) > 1:
        raise ValueError("ambiguous pending append")
    event = rows[0] if rows else None
    if not event and record["latest"].get("id") == identity:
        event = journal.interrupted_event(identity)
    if event:
        if event["event_id"] not in batch["messages"]:
            batch["messages"].append(event["event_id"])
        if not journal._seen(record, bot_id, identity):
            record["seen"].append(identity)
    elif not batch["messages"] and not batch.get("commands"):
        # Оборвались до append. Пустая заготовка не означает команду за простой.
        record.pop("backlog")
        return
    if batch.get("live"):
        seal(record)


def _enqueue(bot, message, text, state, *, live, reviewed=False):
    uid, mid = message.chat.id, message.message_id
    service = office(bot)
    parent = message.reply_to_message
    identity = f"message:{mid}"
    record = journal.bot_state(state, bot.id)
    if "writing" in record.get("backlog", {}):
        _recover_writing(record, bot.id)
        if journal._seen(record, bot.id, identity):
            journal.save_state(state)
            return
    if live and record.get("backlog"):
        seal(record)
    # Старый формат мог сохранить активную серию прямо в backlog.
    pending = record.get("backlog")
    latest = record["latest"]
    if pending and (latest.get("session_id") == pending["sid"]
                    or latest.get("delivery", {}).get("session") == pending["sid"]):
        seal(record)
    batch = record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
    if live:
        batch["live"] = True
    if text.startswith("/"):
        batch["commands"] = True
        # Групповые и служебные ссылки не открывают личный разговор.
        command, _, args = text.partition(" ")
        if service and command.partition("@")[0] == "/start" and not args.lstrip().startswith(("g_", "adm_")):
            safe(service.book.private, uid, 0, "start", at=message.date.timestamp(),
                 sender=None if reviewed else message.from_user)
    if not text.startswith("/"):
        sid = batch["sid"]
        # ID сессии известен до append, даже при обрыве между записью и seen.
        batch["writing"] = mid
        journal.save_state(state)
        event = None
        if record["latest"].get("id") == identity:
            event = journal.interrupted_event(identity)
        if not event:
            quote = answer_context.quote(message) if parent else None
            if quote and quote["text"].lstrip().startswith("/"):
                quote = None
            metadata = {"dialogue": True, "reply": quote, "offline": not live}
            if parent or not batch["messages"]:
                answer_context.attach_question(message, metadata)
            event = session_log.append_required(
                session_id=sid, role="user", kind="note", text=text, message_id=mid,
                at=message.date, metadata=metadata,
                reply_to_message_id=parent.message_id if parent else None,
            )
        batch.pop("writing", None)
        batch["messages"].append(event["event_id"])
        if service:
            safe(service.book.private, uid, mid, "message", at=message.date.timestamp(),
                 sender=None if reviewed else message.from_user)
    if live:
        seal(record)
    record["seen"].append(identity)
    journal.save_state(state)


def seal(record):
    if batch := record.pop("backlog", None):
        record.setdefault("returns", []).append(batch)


def close(bot_id, sid):
    state = journal.load_state()
    record = journal.bot_state(state, bot_id)
    queue = record.get("returns", [])
    if queue and queue[0]["sid"] == sid:
        # Только очередь доказывает, что вход из более ранней сессии относится
        # к этой серии. До удаления ссылки закрываем pending на диске.
        messages = queue[0]["messages"]
        if messages and messages[-1].rsplit(":", 1)[0] != sid:
            current = session.get()
            if not current or current.id != sid:
                current = session.read_current()
            if current and current.id == sid and current.pending_answer_event_id == messages[-1]:
                current.pending_answer = current.pending_answer_event_id = current.pending_voice = None
                session.activate(current)
                session.persist_required()
        queue.pop(0)
        if not queue:
            record.pop("returns")
        journal.save_state(state)


def queued(bot_id):
    return bool(journal.bot_state(journal.load_state(), bot_id).get("returns"))


def _recover_admission(record, bot_id):
    """Обрыв живого ввода после записи raw, до фиксации seen.

    Добавляем исходную реплику в начало того же периода, в том числе при
    пустой выдаче. Повторная выдача могла уже попасть в backlog через collect.
    """
    latest = record["latest"]
    identity = latest.get("id", "")
    if (latest.get("status") != "admitting" or not identity.startswith("message:")
            or journal._seen(record, bot_id, identity)):
        return
    event = journal.interrupted_event(identity, bot_id=bot_id)
    if not event or event["metadata"].get("maintenance"):
        return
    if (not event["metadata"].get("dialogue") or event["kind"] != "note"
            or not event["text"].strip() or event["text"].lstrip().startswith("/")):
        raise ValueError("unexpected interrupted input")
    batch = record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
    if event["event_id"] in batch["messages"]:
        raise ValueError("inconsistent admission")
    batch["messages"].insert(0, event["event_id"])
    record["seen"].append(identity)


def seal_pending(bot_id):
    state = journal.load_state()
    dialogue_pause.validate_active(state, bot_id)
    record = journal.bot_state(state, bot_id)
    recovering = "writing" in record.get("backlog", {})
    _recover_writing(record, bot_id)
    _recover_admission(record, bot_id)
    if commands := record.pop("delayed_commands", []):
        # После остановки намерение уже устарело. Применяем правило команд за простой.
        record["seen"].extend(commands)
        record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
    if recovering or record.get("backlog"):
        seal(record)
        journal.save_state(state)


async def finish(bot):
    people = set(users_with_state()) | set(dialogue_pause.active(bot.id))
    for path in (userctx.system_root() / "users").glob(f"*/.ucho/*-input-{bot.id}*.json"):
        if path.parent.parent.name.isdecimal() and not path.parent.parent.is_symlink():
            people.add(int(path.parent.parent.name))
    # Сначала закрываем периоды всех чатов. Ожидание Telegram у первого
    # получателя не должно оставлять открытым период следующего.
    ready = []
    for uid in sorted(people):
        with userctx.user_scope(uid):
            try:
                if dialogue_pause.paused(bot.id, uid):
                    dialogue_pause.hold(bot, uid)
                    continue
                seal_pending(bot.id)
                ready.append(uid)
            except dialogue_pause.STATE_ERRORS as exc:
                log.warning("dialogue paused uid=%s reason=%s", uid, type(exc).__name__)
                dialogue_pause.hold(bot, uid)
    for uid in ready:
        with userctx.user_scope(uid):
            try:
                await finish_ready(bot, uid)
            except (TelegramAPIError, TimeoutError) as exc:
                log.warning("return unavailable uid=%s reason=%s", uid, type(exc).__name__)
            except dialogue_pause.STATE_ERRORS as exc:
                log.warning("dialogue paused uid=%s reason=%s", uid, type(exc).__name__)
                dialogue_pause.hold(bot, uid)


async def finish_ready(bot, uid):
    # Восстановить чистый чат и при отсутствии незавершённой генерации.
    await waiting_messages.cleanup(bot, uid)
    service = office(bot)
    state = pending_input(bot.id, uid)
    if state and state.get("material") and hasattr(service, "review_input"):
        await service.review_input(uid, state)
    if hasattr(service, "review_waiting"):
        await service.review_waiting(uid)
    await finish_user(bot, uid)


async def finish_user(bot, uid):
    from . import private_delivery
    notices = journal.bot_state(journal.load_state(), bot.id).get("return_notices", {})
    for sid, due in notices.items():
        await _plan_notice(bot, uid, sid, due)
    await private_delivery.clarify(bot)
    state = journal.load_state()
    record = journal.bot_state(state, bot.id)
    if not record.get("returns"):
        await resume_dialogue(bot, uid, record["latest"])
        return
    if item := await next_batch(bot, uid):
        await schedule(bot, uid, *item)


async def _plan_notice(bot, uid, sid, due):
    """Один отложенный повтор определённого отказа без исполнения команды."""
    async def retry():
        await asyncio.sleep(max(0, due - time.time()))
        if dialogue_pause.paused(bot.id, uid):
            return
        state = journal.load_state()
        record = journal.bot_state(state, bot.id)
        notices = record.get("return_notices", {})
        if notices.get(sid) != due:
            return
        del notices[sid]
        if not notices:
            del record["return_notices"]
        # До сети снимаем право на повтор. После тайм-аута исход неизвестен.
        journal.save_state(state)
        try:
            await bot.send_message(uid, "Я вернулась.")
        except (TelegramAPIError, TimeoutError):
            log.warning("return notice retry unavailable uid=%s", uid)

    if due <= time.time():
        await retry()
    else:
        with requests.defer():
            await requests.after_admission(retry)


async def next_batch(bot, uid):
    while True:
        record = journal.bot_state(journal.load_state(), bot.id)
        if not record.get("returns"):
            return None
        batch = record["returns"][0]
        sid = batch["sid"]
        delivery = record["latest"].get("delivery")
        if delivery and delivery["session"] == sid:
            if not batch["messages"] or delivery["metadata"].get("answer_to") != batch["messages"][-1]:
                raise ValueError("unexpected delivery for queued input")
            close(bot.id, sid)
            continue
        if not batch["messages"]:
            close(bot.id, sid)
            try:
                await bot.send_message(uid, "Я вернулась.")
            except TelegramRetryAfter as exc:
                state = journal.load_state()
                record = journal.bot_state(state, bot.id)
                due = time.time() + max(1, exc.retry_after)
                record.setdefault("return_notices", {})[sid] = due
                journal.save_state(state)
                await _plan_notice(bot, uid, sid, due)
            except (TelegramAPIError, TimeoutError):
                log.warning("return notice unavailable uid=%s", uid)
            continue
        sessions = {sid} | {key.rsplit(":", 1)[0] for key in batch["messages"]}
        events = {e["event_id"]: e for e in session_log.iter_events(strict=True, sessions=sessions)}
        series = [events[key] for key in batch["messages"]]
        if any(event["role"] != "user" or event.get("telegram_bot_id") != bot.id for event in series):
            raise ValueError("invalid return reference")
        last = series[-1]["event_id"]
        if any(e["role"] == "assistant" and e.get("telegram_bot_id") == bot.id
               and e["session_id"] == sid and e["metadata"].get("answer_to") == last
               and not e["metadata"].get("partial") for e in events.values()):
            close(bot.id, sid)
            continue
        return batch, series, record["latest"].get("id") == "return:" + last


async def resume_dialogue(bot, uid, latest):
    """Возобновляем только живой личный ввод, который уже подтверждён журналом."""
    from .private_reply import restore_reaction

    service = office(bot)
    source = latest.get("raw_event_id")
    if (users.is_allowed(uid) or not source or latest.get("status") not in {"running", "interrupted"}
            or not requests.can_recover(bot.id, source) or (service and (service.book.epoch or service.book.restoring))):
        return
    restored = session.restore_all(only_uid=uid, restore_voice=False)
    if not restored or session.get().pending_answer_event_id != source:
        return

    async def work():
        async with ratelimit.public(uid=uid):
            await restore_reaction(bot, public=True)

    await requests.run(bot, uid, latest["id"], work, resume=True)


async def _process_batch(bot, uid, batch, series, write):
    """Срок хранится на голове очереди. Во время ожидания общий слот модели свободен."""
    sid = batch["sid"]
    while True:
        if retry_at := batch.get("retry_at"):
            await asyncio.sleep(max(0, min(RETRY_SECONDS, retry_at - time.time())))
        if dialogue_pause.paused(bot.id, uid):
            return
        try:
            async with ratelimit.public(uid=uid):
                if "wartime" not in batch:
                    # Повтор после сбоя или перезапуска продолжает тот же ответ.
                    state = journal.load_state()
                    queue = journal.bot_state(state, bot.id).get("returns")
                    if not queue or queue[0]["sid"] != sid:
                        return
                    batch = queue[0]
                    batch["wartime"] = lisa_mode.state()[0]
                    journal.save_state(state)
                await write(bot, event=series[-1], offline=None if batch.get("live") else series,
                            started_mode=batch["wartime"])
        except LLMError as exc:
            state = journal.load_state()
            record = journal.bot_state(state, bot.id)
            queue = record.get("returns")
            if (not queue or queue[0]["sid"] != sid or record["latest"].get("delivery")
                    or dialogue_pause.paused(bot.id, uid)):
                return
            if exc.retryable and not retry_at:
                batch = queue[0]
                batch["retry_at"] = time.time() + RETRY_SECONDS
                journal.save_state(state)
                requests.current().failed = False
                continue
            # Окончательный отказ фиксируем раньше уведомления, чтобы обрыв
            # уведомления не запустил генерацию и не задержал следующий текст.
            requests.current().failed = True
            close(bot.id, sid)
            await requests.finish_waiting()
            try:
                await bot.send_message(uid, exc.lisa_reply)
            except (TelegramAPIError, TimeoutError):
                log.warning("return failure notice unavailable uid=%s", uid)
            return
        if batch.get("live") and not dialogue_pause.paused(bot.id, uid):
            close(bot.id, sid)
        return


async def schedule(bot, uid, batch, series, resume):
    from ..apple_telegram import _write

    async def prepare():
        last = series[-1]
        current = session.start(persist_empty=False)
        current.id = batch["sid"]
        current.pending_answer = last["text"]
        current.pending_answer_event_id = last["event_id"]
        session.persist_required(sync_parent=not requests.current().admitting)
        requests.mark_raw(last)
        return {"event": last}

    async def work():
        nonlocal batch, series
        while True:
            await _process_batch(bot, uid, batch, series, _write)
            if dialogue_pause.paused(bot.id, uid):
                return
            state = journal.load_state()
            queue = journal.bot_state(state, bot.id).get("returns")
            if not queue or queue[0]["sid"] == batch["sid"]:
                return
            item = await next_batch(bot, uid)
            if not item:
                return
            batch, series, _ = item
            # Та же задача сохраняет порядок чата. Сохраняем границу перед
            # созданием следующей сессии, не заменяя активную задачу собой.
            req = requests.current()
            from .private_delivery import reconcile
            reconcile(bot.id, journal.bot_state(state, bot.id)["latest"])
            req.id = "return:" + series[-1]["event_id"]
            req.failed = False
            state = journal.load_state()
            record = journal.bot_state(state, bot.id)
            journal.replace_latest(record, {"id": req.id, "status": "running"})
            record["seen"].append(req.id)
            journal.save_state(state)
            req.prepared = await prepare()

    await requests.run(bot, uid, "return:" + series[-1]["event_id"], work, prepare=prepare, resume=resume)
