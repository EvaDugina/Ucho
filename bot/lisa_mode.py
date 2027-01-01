"""Общий образ в личке и отдельные образы бесед и каналов одного бота."""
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


def _read():
    try:
        value = json.loads(_path().read_text("utf-8"))
    except FileNotFoundError:
        value = {"wartime": False, "version": 0}
    if (not isinstance(value, dict) or type(value.get("wartime")) is not bool
            or type(value.get("version")) is not int
            or type(value.get("initial", False)) is not bool
            or not isinstance(value.get("chats", {}), dict)
            or any(type(v) is not bool for v in value.get("chats", {}).values())):
        raise ValueError("Повреждена настройка режима Лизы")
    # При первой записи отделяем прежний общий образ от дальнейших изменений ЛС.
    value.setdefault("initial", value["wartime"])
    value.setdefault("chats", {})
    return value


def _mode(value, chat):
    if chat is None or chat > 0:
        return value["wartime"]
    return value["chats"].get(str(chat), value["initial"])


def state(chat=None):
    value = _read()
    return _mode(value, chat), value["version"]


def modes(chats):
    value = _read()
    return {chat: _mode(value, chat) for chat in chats}


def change(enabled, version, chat=None):
    # Проверка и замена синхронны. Старая кнопка не отменяет более поздний выбор.
    value = _read()
    if version != value["version"]:
        return False
    if chat is None:
        value["wartime"] = enabled
    elif chat < 0:
        value["chats"][str(chat)] = enabled
    else:
        raise ValueError("Для личных диалогов действует общий режим")
    value["version"] += 1
    atomic_write_json(_path(), value)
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


def generation(saved=None, *, chat=None):
    # Новая задача может унаследовать ContextVar от родителя ещё в очереди.
    # Сохранённый режим нужен только для продолжения уже начатого ответа.
    return using(state(chat)[0] if saved is None else saved)


def label(enabled):
    return "Военное положение" if enabled else "Обычный"


def preview(enabled, active):
    result = "Образ записи · " + label(enabled)
    if active is None:
        result += "\nУ получателей разные образы. Все получат один и тот же текст."
    elif active != enabled:
        result += "\nТекущий режим · " + label(active)
    return result
