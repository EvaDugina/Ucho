"""Чтение и запись состояния владельца, нумерация вопросов."""
from __future__ import annotations

import json
import logging

from ..atomic import atomic_write_json
from ..storage import layout
from ..storage.log import append_log

log = logging.getLogger(__name__)


def _load_state() -> dict:
    sf = layout.state_file()
    if sf.is_symlink():
        log.error("refusing symlinked _state.json")
        return {"last_q_num": 0}
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            raise ValueError("_state.json root must be an object")
        except Exception:
            log.exception("failed to load state, resetting")
            append_log("warn", "state_corrupted", "_state.json unreadable, resetting to 0")
    return {"last_q_num": 0}


def _save_state(state: dict) -> None:
    layout.ensure_layout()
    atomic_write_json(layout.state_file(), state)


def next_q_num() -> int:
    state = _load_state()
    try:
        current = max(0, int(state.get("last_q_num", 0)))
    except (TypeError, ValueError):
        current = 0
    state["last_q_num"] = current + 1
    _save_state(state)
    return state["last_q_num"]
