"""Дневник доступен только владельцу, в том числе после восстановления старого vault."""
from .config import OWNER_TELEGRAM_ID


def allowed_ids() -> set[int]:
    return {OWNER_TELEGRAM_ID}


def is_allowed(uid: int) -> bool:
    return uid == OWNER_TELEGRAM_ID


def is_owner(uid: int) -> bool:
    return uid == OWNER_TELEGRAM_ID
