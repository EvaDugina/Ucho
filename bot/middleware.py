"""Личный чат владельца и request-scoped user."""
from __future__ import annotations

import logging

from aiogram import BaseMiddleware
from aiogram.enums import ChatType, ContentType
from aiogram.types import CallbackQuery, Message, TelegramObject

from . import model_context, userctx, users

log = logging.getLogger(__name__)


def is_private_user_chat(event: Message | CallbackQuery, uid: int) -> bool:
    """Принимать только личный чат самого отправителя, включая callback кнопки."""
    if isinstance(event, Message):
        chat = event.chat
    elif isinstance(event, CallbackQuery):
        chat = event.message.chat if event.message is not None else None
    else:
        return False
    return chat is not None and chat.type == ChatType.PRIVATE and chat.id == uid


class AccessMiddleware(BaseMiddleware):
    """Принимать сообщения и callback только в личном чате владельца."""

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        uid = user.id if user is not None else None
        experiment = model_context.experiment.get()
        allowed = uid == experiment.uid if experiment else users.is_allowed(uid)
        if uid is None or not allowed or not is_private_user_chat(event, uid):
            return
        userctx.set_user(uid)
        if isinstance(event, Message):
            if model_context.minimal() and event.content_type == ContentType.LOCATION:
                await event.answer("Я принимаю только текст.")
                return
            # У venue тоже есть location. Принимаем только отдельную статическую точку.
            if (experiment is None and event.content_type == ContentType.LOCATION
                    and event.venue is None and event.caption is None and event.location.live_period is None):
                return await handler(event, data)
            if event.text is None:
                log.info(
                    "ignored non-text message: uid=%s kind=%s message_id=%s",
                    uid,
                    event.content_type,
                    event.message_id,
                )
                try:
                    await event.answer("Я принимаю только текст.")
                except Exception:
                    log.exception("failed to send non-text reply to %s", uid)
                return
            text = event.text
            kind = "command" if text.startswith("/") else "text"
            log.info(
                "incoming message: uid=%s kind=%s message_id=%s text_len=%s",
                uid,
                kind,
                event.message_id,
                len(text),
            )
        elif isinstance(event, CallbackQuery):
            log.info("incoming callback: uid=%s data=%s", uid, event.data or "")
        return await handler(event, data)
