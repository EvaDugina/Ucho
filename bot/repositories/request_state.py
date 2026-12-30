"""Журнал приёма и индекс старых ключей одного пользователя."""
import json
import math
import sqlite3

from .. import command_catalog, formatting, session_log, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..id_index import IdIndex

RECENT_IDS = 64


def load_state() -> dict:
    path = userctx.user_root() / "_request.json"
    if path.is_symlink():
        raise ValueError("unsafe request runtime")
    if not path.exists():
        return {"bots": {}}
    return validate_state(json.loads(path.read_text("utf-8")))


def validate_state(state):
    """Та же проверка применяется к остановленному журналу перед откатом."""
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
        if type(record.get("indexed", False)) is not bool:
            raise ValueError("invalid request index flag")
        if not isinstance(record.get("returns", []), list):
            raise ValueError("invalid return queue")
        notices = record.get("return_notices", {})
        if not isinstance(notices, dict) or any(
            not key.isalnum() or type(due) not in (int, float) or not 0 < due < 10**12
            for key, due in notices.items()
        ):
            raise ValueError("invalid return notice")
        delayed = record.get("delayed_commands", [])
        if not isinstance(delayed, list) or not all(
            isinstance(item, str) and item.startswith("message:") for item in delayed
        ):
            raise ValueError("invalid delayed command")
        latest = record["latest"]
        if (not isinstance(latest.get("id", ""), str)
                or latest.get("session_id") is not None and not isinstance(latest["session_id"], str)):
            raise ValueError("invalid request identity")
        if "entry" in latest:
            validate_entry(latest, bot_id)
        if "delivery" in latest:
            validate_delivery(latest, bot_id)
        if "open_delivery" in record:
            saved = record["open_delivery"]
            if (not isinstance(saved, dict) or "delivery" not in saved
                    or saved.get("id") == latest.get("id")):
                raise ValueError("invalid open delivery")
            validate_delivery(saved, bot_id)
            if saved["delivery"].get("prompt_token") and saved["delivery"]["prompt"] != record.get("delivery_prompt"):
                raise ValueError("invalid open delivery prompt")
        for batch in ([record["backlog"]] if "backlog" in record else []) + record.get("returns", []):
            if (not isinstance(batch, dict)
                    or not isinstance(batch.get("sid"), str) or not batch["sid"].isalnum()
                    or not isinstance(batch.get("messages"), list)
                    or not all(isinstance(k, str) for k in batch["messages"])):
                raise ValueError("invalid backlog")
            if "wartime" in batch and type(batch["wartime"]) is not bool:
                raise ValueError("invalid return mode")
            if "writing" in batch and (type(batch["writing"]) is not int or batch["writing"] <= 0):
                raise ValueError("invalid pending append")
            if "retry_at" in batch and (type(batch["retry_at"]) not in (float, int)
                                        or not 0 < batch["retry_at"] < 10**12
                                        or not math.isfinite(batch["retry_at"])):
                raise ValueError("invalid retry deadline")
    return state


def validate_entry(latest, bot_id):
    entry = latest["entry"]
    if (not isinstance(entry, dict) or not isinstance(entry.get("session_id"), str)
            or not session_log.SESSION_ID_RE.fullmatch(entry["session_id"])
            or not latest.get("id") or not isinstance(latest.get("status"), str)
            or "chosen" not in entry or (entry["chosen"] is not None and not isinstance(entry["chosen"], str))):
        raise ValueError("invalid request entry")
    snapshot = entry.get("snapshot")
    if snapshot is None:
        # Ранняя форма без снимка сохраняла только фактический контекст.
        if not isinstance(entry.get("context"), dict):
            raise ValueError("invalid entry context")
    elif (not isinstance(snapshot, dict) or str(snapshot.get("bot_id")) != bot_id
          or snapshot.get("mode") not in ("reaction", *command_catalog.MODES)
          or not isinstance(snapshot.get("data"), dict) or not isinstance(snapshot.get("sources"), list)
          or not all(isinstance(key, str) for key in snapshot["sources"])):
        raise ValueError("invalid entry snapshot")


def validate_delivery(latest, bot_id):
    item = latest["delivery"]
    if (not isinstance(item, dict) or str(item.get("bot")) != bot_id
            or item.get("uid") != userctx.current_uid() or item.get("version") != 1
            or not isinstance(item.get("request"), str) or item["request"] != latest.get("id")
            or not isinstance(item.get("session"), str) or not session_log.SESSION_ID_RE.fullmatch(item["session"])
            or not {"q_num", "kind", "reply"} <= item.keys()
            or type(item.get("recorded", False)) is not bool
            or not isinstance(item.get("metadata"), dict)
            or item["metadata"].get("mode") not in ("reaction", *command_catalog.MODES)
            or not isinstance(item["kind"], str) or not item["kind"]
            or not isinstance(item.get("parts"), list) or not item["parts"]
            or not all(isinstance(p, str) for p in item["parts"])
            or not isinstance(item.get("ids"), list) or not all(type(i) is int and i > 0 for i in item["ids"])
            or len(set(item["ids"])) != len(item["ids"])
            or type(item.get("index")) is not int or item["index"] != len(item["ids"])
            or len(item["ids"]) > len(item["parts"])
            or item.get("status") not in ("sending", "unknown", "sent", "resend_requested", "ask_again",
                                         "resending", "resend_unknown", "confirmed_by_user", "declined")
            or (item["status"] == "sent") != (len(item["parts"]) == len(item["ids"]))):
        raise ValueError("invalid delivery journal")
    formatting.validate_delivery(item)
    meta = item["metadata"]
    source = meta.get("answer_to")
    if meta["mode"] == "reaction":
        if item["kind"] != "reaction" or not isinstance(source, str) or not source:
            raise ValueError("invalid reaction source")
    elif source is not None or item["kind"] != ("question" if meta["mode"] == "question" else "miniature"):
        raise ValueError("invalid command delivery")
    if "question_retry_at" in item:
        due = item["question_retry_at"]
        if (type(due) not in (int, float) or not 0 < due < 10**12 or item.get("prompt") is not None
                or item["status"] != "unknown"):
            raise ValueError("invalid question retry")
    if "prompt_token" in item:
        token = item["prompt_token"]
        if (not item.get("prompt") or not isinstance(token, str) or len(token) != 16
                or any(c not in "0123456789abcdef" for c in token)):
            raise ValueError("invalid delivery prompt")
    for key in ("prompt", "reply", "decision"):
        value = item.get(key)
        if value is not None and (type(value) is not int or value <= 0):
            raise ValueError("invalid message reference")


def bot_state(state: dict, bot_id: int) -> dict:
    return state["bots"].setdefault(str(bot_id), {"seen": [], "latest": {}, "waiting": None})


def replace_latest(record, latest):
    # Переносим только уже показанный вопрос и незавершённую досылку.
    # Обрыв до отправки вопроса не должен порождать его поверх новой беседы.
    letter = record["latest"].get("delivery")
    if letter and letter["request"] != latest["id"] and (
        letter.get("prompt_token") or letter.get("prompt") and letter["status"] in (
            "resend_requested", "resending", "resend_unknown"
        )
    ):
        record["open_delivery"] = {"id": letter["request"], "delivery": letter}
    record["latest"] = latest


def waiting_entries(record: dict, uid: int) -> list[dict]:
    # До одновременных генераций в личке здесь лежало одно сообщение.
    entries = record.get("waiting") or []
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    return [item for item in entries if isinstance(item, dict) and item.get("chat_id") == uid
            and type(item.get("message_id")) is int and item["message_id"] > 0
            and isinstance(item.get("request_id"), str)]


def _index():
    return IdIndex(userctx.user_root() / ".ucho" / "requests.sqlite3")


def check_index(record, bot_id, request_id=""):
    """До подтверждения входа проверяем именно тот ключ, который нужен обработчику."""
    if not record.get("indexed"):
        return
    try:
        _index().contains(f"{bot_id}:{request_id}".encode())
    except sqlite3.Error as exc:
        # Отсутствие индекса не означает, что старое действие можно выполнить снова.
        raise ValueError("unavailable request index") from exc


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


def interrupted_event(key, *, bot_id=None):
    """Редкая сверка после прерывания между append и фиксацией seen."""
    prefix, _, mid = key.partition(":")
    if prefix != "message" or not mid.isdecimal():
        return None
    # Не применяем строгую проверку к несвязанным старым сессиям.
    if bot_id is None:
        bot_id = telegram_ids.current_bot_id()
    matches = [e for e in session_log.iter_events()
               if e.get("role") == "user" and e.get("telegram_message_id") == int(mid)
               and e.get("telegram_bot_id") == bot_id]
    if len(matches) > 1:
        raise ValueError("ambiguous interrupted request")
    return matches[0] if matches else None
