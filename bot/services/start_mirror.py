"""Зеркальце до и после миниатюры /start."""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import FSInputFile

from .. import model_context, request_runtime

log = logging.getLogger(__name__)
PACK = "VYABLOKAH"
# Зеркальце 🤧 проверено по изображению. Порядок набора и эмодзи могут измениться.
MIRROR_ID = "AgADwagAAqZNYUk"
LOCAL_FILE = Path(__file__).parents[1] / "assets" / "start-mirror.webp"
Source = Literal["pack", "copy"]


@lru_cache(maxsize=8)
def _files(bot_id: int) -> dict[Source, str]:
    # Telegram выдаёт каждому боту собственные file_id для отправки.
    return {}


async def _find_mirror(bot: Bot) -> str | None:
    try:
        pack = await bot.get_sticker_set(PACK, request_timeout=5)
    except (TelegramAPIError, OSError):
        log.warning("Набор зеркальца недоступен, используем копию")
        return None
    return next((s.file_id for s in pack.stickers if s.file_unique_id == MIRROR_ID), None)


async def send(bot: Bot, chat_id: int, source: Source = "pack") -> Source | None:
    """Вернуть источник первого зеркальца, чтобы закрыть текст тем же стикером."""
    if model_context.experiment.get() is not None:
        # Студия показывает обе копии локально, даже если у неё нет токена Telegram.
        source = "copy"
    files = _files(bot.id)
    if source == "pack" and "pack" not in files:
        original = await _find_mirror(bot)
        if original:
            files["pack"] = original
    try:
        # Если начали с копии, до следующего /start к набору не возвращаемся.
        sources: tuple[Source, ...] = ("pack", "copy") if source == "pack" else ("copy",)
        for kind in sources:
            if kind not in files:
                continue
            request_runtime.check()
            try:
                await bot.send_sticker(chat_id, files[kind], disable_notification=True)
                return kind
            except TelegramBadRequest:
                files.pop(kind, None)

        request_runtime.check()
        sent = await bot.send_sticker(chat_id, FSInputFile(LOCAL_FILE), disable_notification=True)
        if sent.sticker:
            files["copy"] = sent.sticker.file_id
        return "copy"
    except (TelegramAPIError, OSError):
        # Ответ мог потеряться уже после доставки. Не дублируем стикер и не теряем текст.
        log.warning("Не удалось подтвердить отправку зеркальца")
        return None
