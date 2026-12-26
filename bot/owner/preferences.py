"""Настройки новых публикаций владельца, отдельно от личного разговора."""
from __future__ import annotations

import json

from .. import userctx
from ..atomic import atomic_write_json

PERIODS = {"day": "За весь день", "visit": "После визита", "week": "За неделю"}
HISTORY = {"people": "Переписка участников", "lisa": "Реплики Лизы"}
SURROUNDINGS = {"time": "Время суток", "place": "Место", "weather": "Погода"}
SWITCHES = {**HISTORY, **SURROUNDINGS}


def _read():
    path = userctx.user_root() / "_send_context.json"
    if path.is_symlink():
        raise ValueError("Недопустимый путь настроек публикации")
    try:
        return path, json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return path, {}


def load(bot_id, mode):
    _, data = _read()
    saved = data.get(str(bot_id), {}).get(mode, {})
    return {key: saved.get(key, True) is True for key in SWITCHES}


def confirm(bot_id, item):
    # Пока открыт экран, в другой публикации могли изменить скрытые здесь флажки.
    path, data = _read()
    saved = data.setdefault(str(bot_id), {}).setdefault(item.mode, {})
    keys = SWITCHES if item.history_allowed else SURROUNDINGS
    saved.update({key: item.flags[key] for key in keys})
    atomic_write_json(path, data)
