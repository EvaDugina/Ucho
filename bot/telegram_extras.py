"""Недостающие в aiogram 3.13 методы. Запросы проходят через штатную сессию бота."""
from __future__ import annotations

from aiogram.methods.base import TelegramMethod
from aiogram.types import InlineKeyboardMarkup, Message, ReplyParameters
from pydantic import PositiveInt


class SendPrivateNotice(TelegramMethod[Message]):
    # Намеренно отдельный тип. Переход на обычный send_message потерял бы адресата.
    __api_method__ = "sendMessage"
    __returning__ = Message
    chat_id: int
    text: str
    ephemeral_message_parameters: dict[str, PositiveInt]
    reply_markup: InlineKeyboardMarkup
    reply_parameters: ReplyParameters
    message_thread_id: int | None = None
    disable_notification: bool = True


class EditNotice(TelegramMethod[bool]):
    __api_method__ = "editEphemeralMessageText"
    __returning__ = bool
    chat_id: int
    receiver_user_id: PositiveInt
    ephemeral_message_id: PositiveInt
    text: str
    reply_markup: InlineKeyboardMarkup


class DeleteNotice(TelegramMethod[bool]):
    __api_method__ = "deleteEphemeralMessage"
    __returning__ = bool
    chat_id: int
    receiver_user_id: PositiveInt
    ephemeral_message_id: PositiveInt


class SendFolder(TelegramMethod[Message]):
    __api_method__ = "sendRichMessage"
    __returning__ = Message
    chat_id: int
    rich_message: dict
    disable_notification: bool = False


class EditFolder(TelegramMethod[Message]):
    __api_method__ = "editMessageText"
    __returning__ = Message
    chat_id: int
    message_id: int
    rich_message: dict
