"""Контекст собеседника привязывает файловые операции к `<vault>/users/<uid>`.

Middleware устанавливает uid для Telegram-обновлений, восстановление и фоновые
задачи — для своей обработки. ContextVar изолирует значение в каждой asyncio-задаче.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from pathlib import Path

from .config import VAULT_PATH

_current_uid: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "ucho_current_uid", default=None
)


def set_user(uid: int) -> Path:
    """Выставить текущего пользователя. Возвращает его vault-root."""
    _current_uid.set(int(uid))
    return user_root()


@contextmanager
def user_scope(uid: int):
    """После обработки update вернуть контекст вызывающей задачи, включая recovery."""
    token = _current_uid.set(uid)
    try:
        yield
    finally:
        _current_uid.reset(token)


def current_uid() -> int | None:
    return _current_uid.get()


def system_root() -> Path:
    """Глобальный корень vault (`VAULT_PATH`) для system/migration paths."""
    return VAULT_PATH


def user_root() -> Path:
    """Корень данных текущего пользователя: `<vault>/users/<uid>/`.

    Если uid не выставлен — это ошибка вызова data-layer. Глобальный корень
    берётся только через явный `system_root()`, а доступ к конкретному
    пользователю без переключения контекста — через `root_for(uid)`.
    """
    uid = _current_uid.get()
    if uid is None:
        raise RuntimeError(
            "userctx.user_root() called without current uid; "
            "use userctx.system_root() for vault root or userctx.root_for(uid)"
        )
    return VAULT_PATH / "users" / str(uid)


def root_for(uid: int) -> Path:
    """Vault-root конкретного пользователя без переключения контекста."""
    return VAULT_PATH / "users" / str(uid)
