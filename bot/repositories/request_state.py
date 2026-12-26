"""Журнал приёма и индекс старых ключей одного пользователя."""
import json

from .. import session_log, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..id_index import IdIndex

RECENT_IDS = 64


def load_state() -> dict:
    path = userctx.user_root() / "_request.json"
    if path.is_symlink():
        raise ValueError("unsafe request runtime")
    if not path.exists():
        return {"bots": {}}
    state = json.loads(path.read_text("utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("bots"), dict):
        raise ValueError("invalid request runtime")
    for bot_id, record in state["bots"].items():
        if isinstance(record, dict) and "seen" in record:
            # Формат до выделения журнала хранил только ключи повторов.
            record.setdefault("latest", {})
        if (not isinstance(record, dict) or not isinstance(record.get("latest"), dict)
                or not isinstance(record.get("seen"), list)
                or not all(isinstance(key, str) for key in record["seen"])):
            raise ValueError("invalid request journal")
        if not isinstance(record.get("returns", []), list):
            raise ValueError("invalid return queue")
        delayed = record.get("delayed_commands", [])
        if not isinstance(delayed, list) or not all(
            isinstance(item, str) and item.startswith("message:") for item in delayed
        ):
            raise ValueError("invalid delayed command")
        latest = record["latest"]
        if (not isinstance(latest.get("id", ""), str)
                or latest.get("session_id") is not None and not isinstance(latest["session_id"], str)):
            raise ValueError("invalid request identity")
        if "delivery" in latest:
            validate_delivery(latest, bot_id)
        for batch in ([record["backlog"]] if "backlog" in record else []) + record.get("returns", []):
            if (not isinstance(batch, dict)
                    or not isinstance(batch.get("sid"), str) or not batch["sid"].isalnum()
                    or not isinstance(batch.get("messages"), list)
                    or not all(isinstance(k, str) for k in batch["messages"])):
                raise ValueError("invalid backlog")
    return state


def validate_delivery(latest, bot_id):
    item = latest["delivery"]
    if (not isinstance(item, dict) or str(item.get("bot")) != bot_id
            or item.get("uid") != userctx.current_uid() or item.get("version") != 1
            or not isinstance(item.get("request"), str) or item["request"] != latest.get("id")
            or not isinstance(item.get("session"), str) or not item["session"]
            or not {"q_num", "kind", "reply"} <= item.keys()
            or type(item.get("recorded", False)) is not bool
            or not isinstance(item.get("metadata"), dict) or not item["metadata"].get("mode")
            or not isinstance(item.get("parts"), list) or not item["parts"]
            or not all(isinstance(p, str) for p in item["parts"])
            or not isinstance(item.get("ids"), list) or not all(type(i) is int for i in item["ids"])
            or len(set(item["ids"])) != len(item["ids"])
            or item.get("index") != len(item["ids"]) or len(item["ids"]) > len(item["parts"])
            or item.get("status") not in ("sending", "unknown", "sent", "resend_requested", "ask_again",
                                         "resending", "resend_unknown", "confirmed_by_user", "declined")
            or (item["status"] == "sent") != (len(item["parts"]) == len(item["ids"]))):
        raise ValueError("invalid delivery journal")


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
