"""Защита входа, когда текущему состоянию личного диалога нельзя доверять."""

import json
from uuid import uuid4

from aiogram.types import Message

from .. import config, session, session_log, userctx
from ..atomic import atomic_write_json, sync_directory
from ..errors import VaultError
from ..middleware import is_private_user_chat
from ..owner.compose import Unavailable
from ..owner.ledger import enqueue, office
from ..repositories import request_state as journal
from ..validation import safe_user_text

STATE_ERRORS = (ValueError, TypeError, KeyError, OSError, VaultError, Unavailable)


def folder(bot_id, uid):
    root = userctx.root_for(uid)
    path = root / ".ucho" / f"paused-{bot_id}"
    if any(p.is_symlink() for p in (root, path.parent, path)):
        raise OSError("unsafe incident path")
    return path


def paused(bot_id, uid):
    return folder(bot_id, uid).is_dir()


def active(bot_id):
    for path in (userctx.system_root() / "users").glob(f"*/.ucho/paused-{bot_id}"):
        if path.parent.parent.name.isdecimal():
            uid = int(path.parent.parent.name)
            if not path.parent.parent.is_symlink() and not path.parent.is_symlink() and not path.is_symlink() and paused(bot_id, uid):
                yield uid


def _read_incident(file):
    if file.is_symlink():
        raise ValueError("unsafe incident marker")
    data = json.loads(file.read_text("utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]
            or not isinstance(data.get("required", []), list)
            or any(name not in ("_session.json", "_request.json") for name in data.get("required", []))):
        raise ValueError("invalid incident marker")
    return data


def _incident(path, uid):
    # Уведомление не должно зависеть от повторного чтения повреждённого маркера.
    # Оригинал оставляем владельцу. Копия сохраняет идентичность при перезапуске.
    marker = path / "incident.json"
    copy = path / "incident-copy.json"
    try:
        data = _read_incident(copy)
    except (ValueError, OSError):
        try:
            data = _read_incident(marker)
        except (ValueError, OSError):
            root = userctx.root_for(uid)
            data = {"id": uuid4().hex, "required": [
                name for name in ("_session.json", "_request.json") if (root / name).exists()
            ]}
        atomic_write_json(copy, data)
    if not marker.exists() and not marker.is_symlink():
        atomic_write_json(marker, data)
    return data


def hold(bot, uid, message=None):
    """Не трогаем повреждённый журнал. Ошибку записи передаём до polling."""
    path = folder(bot.id, uid)
    path.mkdir(parents=True, exist_ok=True)
    if (
        message
        and message.from_user
        and not message.from_user.is_bot
        and message.from_user.id == uid
    ):
        key = path / f"input-{message.message_id}.json"
        if not key.exists():
            # Сохраняем текст, его происхождение и привязку, без профиля отправителя.
            data = message.model_dump(
                mode="json",
                exclude_none=True,
                by_alias=True,
                include={"message_id", "date", "text", "caption", "forward_origin", "quote"},
            )
            data.update(chat={"id": uid, "type": "private"})
            data["from"] = {"id": uid, "first_name": "Автор", "is_bot": False}
            if parent := message.reply_to_message:
                ref = data["reply_to_message"] = dict(
                    message_id=parent.message_id,
                    date=int(parent.date.timestamp()),
                    chat={"id": parent.chat.id, "type": parent.chat.type},
                )
                if parent.from_user and parent.chat.id == uid and parent.from_user.id in (uid, bot.id):
                    ref["from"] = dict(id=parent.from_user.id, first_name="Автор", is_bot=parent.from_user.is_bot)
                    body, _ = safe_user_text(parent.text or parent.caption or "")
                    if body.startswith("/"):
                        # Маркера достаточно, чтобы исключить и частичную цитату.
                        ref["text"] = "/"
                        data.pop("quote", None)
                    elif body:
                        ref["text" if parent.text else "caption"] = parent.text or parent.caption
                if "text" not in ref and "caption" not in ref:
                    data.pop("quote", None)
            atomic_write_json(key, data)
    incident = _incident(path, uid)["id"]
    sync_directory(path.parent)
    if service := office(bot):
        # Общая рассылка notice включает делегатов. Этот сигнал только для владельца.
        with service.book.db() as db:
            enqueue(db, f"pause:{incident}", "alert", topic="pause", uid=uid)


def _blocked(bot, uid, request_id):
    from ..owner.waiting import pending_items
    from ..owner.war import pending_input

    if paused(bot.id, uid):
        return True
    try:
        validate_active(journal.load_state(), bot.id, request_id=request_id)
        pending_input(bot.id, uid)
        pending_items(bot.id, uid)
    except STATE_ERRORS:
        return True
    return False


def intercept_callback(bot, query):
    if not query.message or query.message.chat.type != "private":
        return False
    uid = query.message.chat.id
    if uid != query.from_user.id or query.from_user.is_bot or userctx.root_for(uid).is_symlink():
        return True
    from ..groups.router import is_revocation

    if is_revocation(query):
        return False
    with userctx.user_scope(uid):
        if not _blocked(bot, uid, f"callback:{query.id}"):
            return False
        if not paused(bot.id, uid):
            hold(bot, uid)
        # Маршрутизатор владельца сверит само действие по одноразовому ключу.
        return not (uid == config.OWNER_TELEGRAM_ID and (query.data or "").startswith("own:"))


def intercept(bot, message, *, offline=False):
    uid = message.chat.id
    if (
        not message.from_user
        or message.from_user.is_bot
        or message.from_user.id != uid
        or not is_private_user_chat(message, uid)
        or userctx.root_for(uid).is_symlink()
    ):
        return False
    with userctx.user_scope(uid):
        if not _blocked(bot, uid, f"message:{message.message_id}"):
            return False
        from ..groups.router import mine
        service = office(bot)
        review = not offline and (
            (uid == config.OWNER_TELEGRAM_ID and message.text == "/admin")
            or bool(service and service.runtime and mine(message.text))
        )
        hold(bot, uid, None if review else message)
        return not review


def _input_id(row, bot_id, key):
    if (not row or row.get("session_id") != key.rsplit(":", 1)[0]
            or row.get("role") != "user" or row.get("telegram_bot_id") != bot_id
            or type(row.get("telegram_message_id")) is not int or row["telegram_message_id"] <= 0
            or row["kind"] != "note" or row["metadata"].get("dialogue") is not True
            or not row["text"].strip() or row["text"].lstrip().startswith("/")):
        raise ValueError("invalid dialogue input")
    return row["telegram_message_id"]


def validate_active(state, bot_id, *, request_id=""):
    """У входа, который ещё можно продолжить, проверяем только связанные с ним файлы."""
    from . import apples

    record = state["bots"].get(str(bot_id), {})
    sources = record.get("sources", {})
    if not isinstance(sources, dict) or any(
        not isinstance(values, list) or not all(isinstance(k, str) and k in apples.SOURCES for k in values)
        for values in sources.values()
    ):
        raise ValueError("invalid dialogue sources")
    overrides = record.get("source_overrides", {})
    if not isinstance(overrides, dict) or any(
        mode not in apples.DEFAULT_SOURCES or not isinstance(values, dict)
        or any(k not in apples.SOURCES or type(v) is not bool for k, v in values.items())
        for mode, values in overrides.items()
    ):
        raise ValueError("invalid dialogue source overrides")
    journal.check_index(record, bot_id, request_id)
    current = session.read_current()
    latest = record.get("latest", {})
    sessions = set()
    admitting = latest.get("status") == "admitting" and latest.get("id", "").startswith("message:")
    if admitting and not latest.get("session_id"):
        # До появления предварительного ID найти можно только читаемое событие.
        if original := journal.interrupted_event(latest["id"], bot_id=bot_id):
            _input_id(original, bot_id, original["event_id"])
            sessions.add(original["session_id"])
    if current and current.pending_answer_event_id:
        sessions.add(current.id)
    batches = list(record.get("returns", []))
    if pending := record.get("backlog"):
        batches.append(pending)
    for batch in batches:
        if any(type(batch.get(flag, False)) is not bool for flag in ("live", "commands")):
            raise ValueError("invalid batch flags")
        if batch.get("live") and (batch.get("commands") or
                                  len(batch["messages"]) + int("writing" in batch) != 1):
            raise ValueError("invalid live batch")
    if len({batch["sid"] for batch in batches}) != len(batches):
        raise ValueError("duplicate dialogue session")
    references = [key for batch in batches for key in batch["messages"]]
    sessions.update(batch["sid"] for batch in batches)
    # После обрыва между raw и seen исходная сессия может предшествовать серии.
    sessions.update(key.rsplit(":", 1)[0] for key in references)
    if latest.get("session_id"):
        sessions.add(latest["session_id"])
    letters = [slot["delivery"] for slot in (latest, record.get("open_delivery", {})) if "delivery" in slot]
    for letter in letters:
        sessions.add(letter["session"])
        for batch in batches:
            if batch["sid"] == letter["session"] and (
                not batch["messages"] or batch["messages"][-1] != letter["metadata"].get("answer_to")
            ):
                raise ValueError("delivery belongs to a different batch")
        if source := letter["metadata"].get("answer_to"):
            sessions.add(source.rsplit(":", 1)[0])
    if sessions:
        rows = session_log.iter_events(strict=True, sessions=sessions)
        if admitting and latest.get("session_id"):
            writes = [row for row in rows if row["session_id"] == latest["session_id"]]
            if writes:
                mid = _input_id(writes[0], bot_id, writes[0]["event_id"])
                if len(writes) != 1 or latest["id"] != f"message:{mid}":
                    raise ValueError("inconsistent live admission")
        events = {e["event_id"]: e for e in rows}
        if len(events) != len(rows) or len(set(references)) != len(references):
            raise ValueError("duplicate event in active dialogue")
        if letters:
            from .private_delivery import confirmed_prefix
            for letter in letters:
                confirmed_prefix(letter, rows)
        # Между append и seen последняя строка ещё не перечислена в messages.
        # Пустой хвост допустим при остановке до записи. Любая существующая
        # строка должна принадлежать именно ожидаемому сообщению.
        if pending and "writing" in pending:
            tail = [e for e in rows if e["session_id"] == pending["sid"]
                    and e["event_id"] not in pending["messages"]]
            if tail:
                if len(tail) != 1 or tail[0].get("telegram_message_id") != pending["writing"]:
                    raise ValueError("unexpected pending append")
                references.append(tail[0]["event_id"])
        message_ids = set()
        for key in references:
            mid = _input_id(events.get(key), bot_id, key)
            if mid in message_ids:
                raise ValueError("duplicate queued input")
            message_ids.add(mid)
        if current and current.pending_answer_event_id:
            row = events.get(current.pending_answer_event_id)
            if (not row or row.get("role") != "user"
                    or row.get("session_id") != current.id and current.pending_answer_event_id not in references):
                raise ValueError("missing pending message")
    return current


def restore_owner(bot, uid):
    """Служба владельца уже доступна. Ошибки записи самого инцидента передаём выше."""
    from ..recovery import migrate_queued

    session.activate(None)
    if not paused(bot.id, uid):
        try:
            session.activate(validate_active(journal.load_state(), bot.id))
            migrate_queued()
            return
        except STATE_ERRORS:
            session.activate(None)
    hold(bot, uid)


def incident_id(bot_id, uid):
    path = folder(bot_id, uid)
    return _incident(path, uid)["id"] if path.is_dir() else None


async def reopen(bot, uid, *, expected=None):
    """Только после явного решения владельца. Вход обрабатывается как при простое."""
    from ..owner.waiting import pending_items
    from ..owner.war import pending_input
    from ..recovery import migrate_queued
    from . import private_delivery, returns

    path = folder(bot.id, uid)
    if not path.is_dir():
        return False
    with userctx.user_scope(uid):
        incident = _read_incident(path / "incident.json")
        if expected is not None and incident["id"] != expected:
            return False
        if incident != _incident(path, uid):
            return False
        for name in ("_request.json", "_session.json"):
            if name in incident.get("required", ["_request.json"]) and not (userctx.user_root() / name).is_file():
                return False
        state = journal.load_state()
        current = validate_active(state, bot.id)
        pending_input(bot.id, uid)
        pending_items(bot.id, uid)
        # Подготовка синхронна до фиксации очереди. Диалог всё ещё на паузе.
        session.activate(current)
        if uid == config.OWNER_TELEGRAM_ID:
            migrate_queued()
        record = journal.bot_state(state, bot.id)
        private_delivery.reconcile(bot.id, record["latest"])
        if saved := record.get("open_delivery"):
            private_delivery.reconcile(bot.id, saved)
        # При повторном открытии после сбоя collect сверит seen каждого входа.
        for file in sorted(path.glob("input-*.json"), key=lambda f: int(f.stem.split("-")[1])):
            if file.is_symlink():
                return False
            msg = Message.model_validate_json(file.read_text("utf-8"), context={"bot": bot})
            if (msg.chat.id != uid or not msg.from_user or msg.from_user.id != uid or msg.from_user.is_bot
                    or file.name != f"input-{msg.message_id}.json" or not returns.collect(bot, msg, reviewed=True)):
                return False
        returns.seal_pending(bot.id)
        reviewed = path.with_name(f"reviewed-{bot.id}-{uuid4().hex}")
        path.rename(reviewed)
        try:
            sync_directory(path.parent)
            await returns.finish_ready(bot, uid)
            if uid == config.OWNER_TELEGRAM_ID:
                from .private_reply import resume_owner
                await resume_owner(bot)
        except STATE_ERRORS:
            if not path.exists():
                reviewed.rename(path)
                sync_directory(path.parent)
            raise
    return True
