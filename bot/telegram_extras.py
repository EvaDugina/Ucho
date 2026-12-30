"""Недостающие в aiogram 3.13 методы. Запросы проходят через штатную сессию бота."""
from __future__ import annotations

from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    InlineKeyboardMarkup,
    InputFile,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    ReplyParameters,
)
from pydantic import PositiveInt


class PrivateReply(TelegramMethod[Message]):
    # Все адресные отправки проходят проверку получателя в TelegramSession.
    __returning__ = Message
    chat_id: int
    ephemeral_message_parameters: dict[str, PositiveInt]
    reply_parameters: ReplyParameters
    message_thread_id: int | None = None
    disable_notification: bool = True


class SendPrivateNotice(PrivateReply):
    __api_method__ = "sendPhoto"
    photo: InputFile
    has_spoiler: bool = True
    caption: str
    caption_entities: list[MessageEntity]
    reply_markup: InlineKeyboardMarkup


class PrivateReminder(PrivateReply):
    __api_method__ = "sendMessage"
    text: str
    entities: list[MessageEntity]
    link_preview_options: LinkPreviewOptions = LinkPreviewOptions(is_disabled=True)


class CheckOriginal(PrivateReply):
    __api_method__ = "sendMessage"
    text: str = "Проверяю, к какому сообщению привязать просьбу о разрешении."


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
