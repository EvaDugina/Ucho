"""Подтверждение нажатия и снятие клавиатуры не меняют результат действия."""
import asyncio
import logging

from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

log = logging.getLogger(__name__)


async def acknowledge(query, text=None):
    try:
        await query.answer(text)
    except (TelegramAPIError, OSError) as exc:
        log.warning("callback acknowledgment failed: %s", type(exc).__name__)


async def remove_buttons(bot, uid: int, mid: int):
    # Право на действие проверяется независимо от успеха правки в Telegram.
    try:
        async with asyncio.timeout(2):
            await bot.edit_message_reply_markup(chat_id=uid, message_id=mid, reply_markup=None)
    except Exception:
        log.warning("Не удалось убрать кнопки сообщения id=%s", mid)


async def remove_stale(query):
    """Не доверяем одному callback_data при очистке неизвестного старого экрана."""
    msg = query.message
    if (isinstance(msg, Message) and msg.chat.type == "private" and msg.chat.id == query.from_user.id
            and msg.from_user and msg.from_user.id == query.bot.id and msg.reply_markup
            and any(b.callback_data == query.data for row in msg.reply_markup.inline_keyboard for b in row)):
        await remove_buttons(query.bot, msg.chat.id, msg.message_id)
