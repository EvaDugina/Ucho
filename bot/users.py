"""Проверка административных прав. Разговор в личном чате их не требует."""
from .config import OWNER_TELEGRAM_ID


def is_allowed(uid: int) -> bool:
    return uid == OWNER_TELEGRAM_ID
