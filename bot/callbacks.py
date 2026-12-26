"""Ответ на нажатие подтверждает получение события, но не успех действия."""
import logging

from aiogram.exceptions import TelegramAPIError


async def acknowledge(query, text=None):
    try:
        await query.answer(text)
    except (TelegramAPIError, OSError) as exc:
        logging.getLogger(__name__).warning("callback acknowledgment failed: %s", type(exc).__name__)
