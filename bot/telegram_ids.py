"""Область номеров сообщений бота в личном чате текущего пользователя."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from aiogram.utils.token import extract_bot_id

from . import userctx
from .config import TELEGRAM_BOT_TOKEN

log = logging.getLogger(__name__)


def current_bot_id() -> int:
    return extract_bot_id(TELEGRAM_BOT_TOKEN)


def _legacy_path() -> Path:
    return userctx.system_root() / ".ucho" / "legacy_telegram_bot.json"


def _legacy_id() -> int | None:
    path = _legacy_path()
    if path.is_symlink():
        log.error("ignoring symlinked legacy Telegram binding")
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["bot_id"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        log.error("ignoring unreadable legacy Telegram binding")
        return None
    return value if type(value) is int and value > 0 else None


def bind_legacy(bot_id: int) -> None:
    """Однократно опубликовать привязку, включая случай конкурентного запуска."""
    if type(bot_id) is not int or bot_id <= 0:
        raise ValueError("Некорректный публичный ID бота")
    path = _legacy_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(json.dumps({"bot_id": bot_id}).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if _legacy_id() != bot_id:
                    raise ValueError("Исторические сообщения уже привязаны к другому боту") from None
        finally:
            temporary.unlink()


@dataclass(frozen=True)
class ChatMessages:
    bot_id: int
    legacy_id: int | None

    @classmethod
    def current(cls) -> ChatMessages:
        return cls(current_bot_id(), _legacy_id())

    def owns(self, record: dict) -> bool:
        owner = record.get("telegram_bot_id", self.legacy_id)
        return type(owner) is int and owner == self.bot_id

    def message_id(self, record: dict) -> int | None:
        if not self.owns(record):
            return None
        return record.get("telegram_message_id", record.get("message_id"))

    def message_ids(self, record: dict) -> list[int]:
        """Все части одной реплики, включая прежний формат с единственным ID."""
        if not self.owns(record):
            return []
        values = record.get("telegram_message_ids")
        if not isinstance(values, list):
            values = [self.message_id(record)]
        ids = []
        for value in values:
            if isinstance(value, str) and value.isdecimal():
                value = int(value)
            if type(value) is int:
                ids.append(value)
        return ids
