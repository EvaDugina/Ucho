"""Журнал приёма и индекс старых ключей одного пользователя."""
import json

from .. import session_log, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..id_index import IdIndex

RECENT_IDS = 64


def load_state() -> dict:
    path = userctx.user_root() / "_request.json"
    if not path.exists():
        return {"bots": {}}
    state = json.loads(path.read_text("utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("bots"), dict):
        raise ValueError("invalid request runtime")
    return state


def bot_state(state: dict, bot_id: int) -> dict:
    return state["bots"].setdefault(str(bot_id), {"seen": [], "latest": {}, "waiting": None})


def _index():
    return IdIndex(userctx.user_root() / ".ucho" / "requests.sqlite3")


def _seen(record, bot_id, request_id):
    return request_id in record["seen"] or (
        record.get("indexed") and _index().contains(f"{bot_id}:{request_id}".encode())
    )


def save_state(state: dict, *, sync_parent=True) -> None:
    for bot_id, record in state["bots"].items():
        ids = record.get("seen", [])
        if len(ids) > RECENT_IDS:
            # Сначала фиксируем старые ID. После сбоя повторная вставка безопасна.
            split = len(ids) - RECENT_IDS // 2
            _index().add(f"{bot_id}:{item}".encode() for item in ids[:split])
            record["indexed"] = True
            del ids[:split]
    atomic_write_json(userctx.user_root() / "_request.json", state, sync_parent=sync_parent)


def interrupted_event(key):
    """Редкая сверка после прерывания между append и фиксацией seen."""
    prefix, _, mid = key.partition(":")
    if prefix != "message" or not mid.isdecimal():
        return None
    return next((e for e in reversed(session_log.iter_events(strict=True))
                 if e.get("role") == "user" and e.get("telegram_message_id") == int(mid)
                 and e.get("telegram_bot_id") == telegram_ids.current_bot_id()), None)
