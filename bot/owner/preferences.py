"""Настройки новых публикаций владельца, отдельно от личного разговора."""
from __future__ import annotations

import json

from .. import userctx
from ..atomic import atomic_write_json
from ..services import apples

PERIODS = {"day": "За весь день", "two_days": "За 2 дня", "week": "За неделю", "visit": "После визита"}
HISTORY = {"people": "Переписка участников", "lisa": "Реплики Лизы"}
SURROUNDINGS = {"time": "Время суток", "weather": "Погода", **apples.BLOCKS}
SWITCHES = {**HISTORY, **SURROUNDINGS}


def _read():
    path = userctx.user_root() / "_send_context.json"
    if path.is_symlink():
        raise ValueError("Недопустимый путь настроек публикации")
    try:
        return path, json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return path, {}


def defaults(mode):
    edition = apples.active_edition()
    keys = edition.defaults("free" if mode in {"war", "selection"} else mode)
    # У публикаций свой выбор переписки. Раньше окружение включалось целиком.
    return {key: key in HISTORY or key in {"time", "place", "weather"} or key in keys for key in SWITCHES}


def load(bot_id, mode, *, channel=False):
    _, data = _read()
    saved = data.get(str(bot_id), {}).get("channel_" + mode if channel else mode, {})
    return {key: saved.get(key, default) is True for key, default in defaults(mode).items()}


def confirm(bot_id, item, mode=None):
    # Пока открыт экран, в другой публикации могли изменить скрытые здесь флажки.
    path, data = _read()
    mode = mode or item.mode
    saved = data.setdefault(str(bot_id), {}).setdefault("channel_" + mode if item.is_channel else mode, {})
    keys = SWITCHES if item.history_allowed else SURROUNDINGS
    baseline = defaults(mode)
    for key in keys:
        if key in item.flags and item.flags[key] != baseline[key]:
            saved[key] = item.flags[key]
        else:
            saved.pop(key, None)
    atomic_write_json(path, data)
