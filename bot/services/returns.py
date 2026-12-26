"""Один период недоступности на бота и личку. В состоянии храним только ссылки."""
from uuid import uuid4

from .. import ratelimit, session, session_log, userctx, users, vault
from .. import request_runtime as requests
from ..middleware import is_private_user_chat
from ..owner.ledger import office, safe
from ..owner.war import hold_offline, pending_input
from ..repositories import request_state as journal
from ..validation import safe_user_text
from . import answer_context


def users_with_state():
    for path in (userctx.system_root() / "users").glob("*/_request.json"):
        if path.parent.name.isdecimal() and not path.parent.is_symlink() and not path.is_symlink():
            yield int(path.parent.name)


def collect(bot, message):
    """True, если решение принято. Неизвестные команды также не попадают в память."""
    uid = message.chat.id
    if not (message.from_user and not message.from_user.is_bot and
            message.from_user.id == uid and is_private_user_chat(message, uid)):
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
            if service and service.book.epoch and not users.is_allowed(uid):
                return False  # ручное отсутствие имеет собственную очередь
        batch = record.setdefault("backlog", {"sid": uuid4().hex, "messages": []})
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
                event = session_log.append_required(
                    session_id=sid, role="user", kind="note", text=text, message_id=mid,
                    at=message.date, metadata={"dialogue": True, "reply": quote, "offline": True},
                )
            batch.pop("writing", None)
            batch["messages"].append(event["event_id"])
            if service:
                safe(service.book.private, uid, mid, "message", at=message.date.timestamp())
        record["seen"].append(identity)
        journal.save_state(state)
    return True


def close(bot_id, sid):
    state = journal.load_state()
    record = journal.bot_state(state, bot_id)
    if record.get("backlog", {}).get("sid") == sid:
        record.pop("backlog")
        journal.save_state(state)


async def finish(bot):
    service = office(bot)
    if service and hasattr(service, "review_input"):
        for path in (userctx.system_root() / "users").glob(f"*/.ucho/war-input-{bot.id}.json"):
            if not path.parent.parent.name.isdecimal():
                continue
            uid = int(path.parent.parent.name)
            state = pending_input(bot.id, uid)
            if state and state.get("material"):
                await service.review_input(uid, state)
    for uid in users_with_state():
        with userctx.user_scope(uid):
            from . import private_delivery
            await private_delivery.clarify(bot)
            record = journal.bot_state(journal.load_state(), bot.id)
            batch = record.get("backlog")
            if not batch:
                await resume_dialogue(bot, uid, record["latest"])
                continue
            latest = record["latest"]
            if latest.get("delivery", {}).get("session") == batch["sid"]:
                close(bot.id, batch["sid"])
                continue
            if not batch["messages"]:
                close(bot.id, batch["sid"])
                await bot.send_message(uid, "Я вернулась.")
            else:
                await schedule(bot, uid, batch, record)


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


async def schedule(bot, uid, batch, record):
    from ..apple_telegram import _write

    sid = batch["sid"]
    sources = set(batch["messages"])
    events = {e["event_id"]: e for e in session_log.iter_events(strict=True)
              if e.get("session_id") == sid or e["event_id"] in sources}
    series = [events[key] for key in batch["messages"]]
    last = series[-1]
    if any(e["metadata"].get("answer_to") == last["event_id"] for e in events.values()):
        close(bot.id, sid)
        return
    key = "return:" + last["event_id"]

    async def prepare():
        current = session.start(persist_empty=False)
        current.id = sid
        current.pending_answer = last["text"]
        current.pending_answer_event_id = last["event_id"]
        session.persist_required(sync_parent=not requests.current().admitting)
        requests.mark_raw(last)
        return {"event": last}

    async def work():
        async with ratelimit.public(uid=uid):
            await _write(bot, event=last, offline=series)

    await requests.run(bot, uid, key, work, prepare=prepare, resume=record["latest"].get("id") == key)
