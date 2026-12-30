"""Один выбор владельца на бота. Снимок образа живёт только в задаче генерации."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar

from .atomic import atomic_write_json

_snapshot = ContextVar("lisa_wartime", default=None)


def _path():
    from . import telegram_ids, userctx

    path = userctx.system_root() / ".ucho" / f"lisa-mode-{telegram_ids.current_bot_id()}.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("Ссылка в пути настройки Лизы")
    return path


def state():
    try:
        value = json.loads(_path().read_text("utf-8"))
    except FileNotFoundError:
        return False, 0
    if (not isinstance(value, dict) or type(value.get("wartime")) is not bool
            or type(value.get("version")) is not int):
        raise ValueError("Повреждена настройка режима Лизы")
    return value["wartime"], value["version"]


def change(enabled, version):
    # Проверка и замена синхронны. Старая кнопка не отменяет более поздний выбор.
    if version != state()[1]:
        return False
    atomic_write_json(_path(), {"wartime": enabled, "version": version + 1})
    return True


def current():
    pinned = _snapshot.get()
    return state()[0] if pinned is None else pinned


@contextmanager
def using(enabled):
    token = _snapshot.set(enabled)
    try:
        yield enabled
    finally:
        _snapshot.reset(token)


def generation(saved=None):
    # Новая задача может унаследовать ContextVar от родителя ещё в очереди.
    # Сохранённый режим нужен только для продолжения уже начатого ответа.
    return using(state()[0] if saved is None else saved)


def label(enabled):
    return "Военное положение" if enabled else "Обычный"


def preview(enabled):
    active = state()[0]
    result = "Образ записи · " + label(enabled)
    if active != enabled:
        result += "\nТекущий режим · " + label(active)
    return result
