"""Короткий обзор выпуска для личного чата владельца."""
from __future__ import annotations

import asyncio
import os
import re
import sys

from aiogram.types import LinkPreviewOptions

from bot.config import OWNER_TELEGRAM_ID
from bot.main import create_bot

_PREFIX = re.compile(r"^([a-z]+)(?:\([^)]+\))?!?:\s*", re.IGNORECASE)
_SECTIONS = {"feat": "Что нового", "fix": "Исправления", "other": "Другие изменения"}
_LIMIT = 8


def format_notes(version: str, history: str) -> str:
    # Сборки вне выпуска могут содержать SHA или вывод git describe вместо тега.
    label = f" · {version}" if re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version) else ""
    sections = {key: [] for key in _SECTIONS}
    seen = set()
    for record in history.split("\n"):
        # Git отделяет заголовок и пометки Patch-note нулевыми байтами.
        subject, *notes = record.split("\0")
        prefix = _PREFIX.match(subject)
        kind = prefix[1].lower() if prefix else ""
        section = kind if kind in sections else "other"
        descriptions = [note for note in notes if note.strip()]
        for item in descriptions or [_PREFIX.sub("", subject)]:
            text = " ".join(item.split())
            if not text or text.casefold() in seen:
                continue
            seen.add(text.casefold())
            if len(text) > 180:
                text = text[:179].rstrip() + "…"
            sections[section].append("• " + text[0].upper() + text[1:])

    if not seen:
        return f"🍎 Яблонная запущена{label}\n\nНовых записей об изменениях нет."

    # Даже восемь строк из одних эмодзи помещаются в одно сообщение Telegram.
    blocks = [f"🍎 Яблонная обновлена{label}"]
    remaining = _LIMIT
    for key, items in sections.items():
        if items and remaining:
            visible = items[:remaining]
            blocks.append("\n".join([_SECTIONS[key], *visible]))
            remaining -= len(visible)
    if len(seen) > _LIMIT:
        blocks.append(f"Остальные изменения · {len(seen) - _LIMIT}")
    return "\n\n".join(blocks)


async def notify_owner(revision: str, history: str) -> None:
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Неизвестная ревизия")
    if OWNER_TELEGRAM_ID <= 0:
        raise ValueError("Для уведомления нужен личный чат владельца")
    text = format_notes(os.environ.get("UCHO_VERSION", ""), history)
    async with asyncio.timeout(20), create_bot() as bot:
        await bot.send_message(
            OWNER_TELEGRAM_ID, text, parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


if __name__ == "__main__":
    # Сетевые ошибки могут содержать адрес запроса. Скрипту нужен только код выхода.
    try:
        asyncio.run(notify_owner(sys.argv[1], sys.stdin.buffer.read().decode("utf-8", "replace")))
    except Exception:
        sys.exit(1)
