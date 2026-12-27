"""Один период недоступности на бота и личку. В состоянии храним только ссылки."""
import asyncio
import logging
import time
from uuid import uuid4

from aiogram.exceptions import TelegramAPIError

from .. import ratelimit, session, session_log, userctx, users, vault
from .. import request_runtime as requests
from ..errors import LLMError
from ..middleware import is_private_user_chat
from ..owner.ledger import office, safe
from ..owner.war import hold_offline, pending_input
from ..repositories import request_state as journal
from ..validation import safe_user_text
from . import answer_context, dialogue_pause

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
                from .private_delivery import decide
                decide(message, record["latest"].get("delivery"))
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
        # Старый формат мог сохранить активную серию прямо в backlog.
        pending = record.get("backlog")
        latest = record["latest"]
        if pending and (latest.get("session_id") == pending["sid"]
                        or latest.get("delivery", {}).get("session") == pending["sid"]):
            seal(record)
        batch = record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
        if live:
            batch["live"] = True
        if not text.startswith("/"):
            sid = batch["sid"]
            # ID сессии известен до append, даже при обрыве между записью и seen.
            if batch.get("writing") != mid:
                batch["writing"] = mid
                journal.save_state(state)
                event = None
            else:
                event = next((e for e in session_log.session_events(sid)
                              if e["telegram_message_id"] == mid), None)
            if not event and record["latest"].get("id") == identity:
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
                safe(service.book.private, uid, mid, "message", at=message.date.timestamp())
        if live:
            seal(record)
        record["seen"].append(identity)
        journal.save_state(state)
    return True


def seal(record):
    if batch := record.pop("backlog", None):
        record.setdefault("returns", []).append(batch)


def close(bot_id, sid):
    state = journal.load_state()
    record = journal.bot_state(state, bot_id)
    queue = record.get("returns", [])
    if queue and queue[0]["sid"] == sid:
        queue.pop(0)
        if not queue:
            record.pop("returns")
        journal.save_state(state)


def queued(bot_id):
    return bool(journal.bot_state(journal.load_state(), bot_id).get("returns"))


def seal_pending(bot_id):
    state = journal.load_state()
    dialogue_pause.validate_active(state, bot_id)
    record = journal.bot_state(state, bot_id)
    if commands := record.pop("delayed_commands", []):
        # После остановки намерение уже устарело. Применяем правило команд за простой.
        record["seen"].extend(commands)
        record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
    if record.get("backlog"):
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
    service = office(bot)
    state = pending_input(bot.id, uid)
    if state and state.get("material") and hasattr(service, "review_input"):
        await service.review_input(uid, state)
    if hasattr(service, "review_waiting"):
        await service.review_waiting(uid)
    await finish_user(bot, uid)


async def finish_user(bot, uid):
    from . import private_delivery
    await private_delivery.clarify(bot)
    state = journal.load_state()
    record = journal.bot_state(state, bot.id)
    if not record.get("returns"):
        await resume_dialogue(bot, uid, record["latest"])
        return
    if item := await next_batch(bot, uid):
        await schedule(bot, uid, *item)


async def next_batch(bot, uid):
    while True:
        record = journal.bot_state(journal.load_state(), bot.id)
        if not record.get("returns"):
            return None
        batch = record["returns"][0]
        sid = batch["sid"]
        if record["latest"].get("delivery", {}).get("session") == sid:
            close(bot.id, sid)
            continue
        if not batch["messages"]:
            close(bot.id, sid)
            try:
                await bot.send_message(uid, "Я вернулась.")
            except (TelegramAPIError, TimeoutError):
                log.warning("return notice unavailable uid=%s", uid)
            continue
        sessions = {sid} | {key.rsplit(":", 1)[0] for key in batch["messages"]}
        events = {e["event_id"]: e for e in session_log.iter_events(strict=True, sessions=sessions)}
        series = [events[key] for key in batch["messages"]]
        if any(event["role"] != "user" or event.get("telegram_bot_id") != bot.id for event in series):
            raise ValueError("invalid return reference")
        last = series[-1]["event_id"]
        if any(e["metadata"].get("answer_to") == last and not e["metadata"].get("partial")
               for e in events.values()):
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
                await write(bot, event=series[-1], offline=None if batch.get("live") else series)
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
            record["latest"] = {"id": req.id, "status": "running"}
            record["seen"].append(req.id)
            journal.save_state(state)
            req.prepared = await prepare()

    await requests.run(bot, uid, "return:" + series[-1]["event_id"], work, prepare=prepare, resume=resume)
