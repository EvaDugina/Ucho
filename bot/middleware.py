"""Изоляция личных чатов. Архивные маршруты по-прежнему доступны владельцу."""
from __future__ import annotations

import logging

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message, TelegramObject

from . import lisa_lines, model_context, userctx, users, vault
from .callbacks import acknowledge, remove_stale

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
    def __init__(self, *, public_dialogue=False):
        self.public_dialogue = public_dialogue

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        uid = user.id if user is not None else None
        experiment = model_context.experiment.get()
        if uid is None or user.is_bot or not is_private_user_chat(event, uid):
            return
        from .services.private_delivery import is_choice
        delivery = self.public_dialogue and isinstance(event, CallbackQuery) and is_choice(event)
        if experiment:
            if uid != experiment.uid:
                return
            if not experiment.owner and (not self.public_dialogue or isinstance(event, CallbackQuery)):
                return
        elif not delivery and not users.is_allowed(uid) and (not self.public_dialogue or isinstance(event, CallbackQuery)):
            from .owner.access import profile
            if not isinstance(event, CallbackQuery) or not self.public_dialogue or not profile(event.bot, uid):
                if self.public_dialogue and isinstance(event, CallbackQuery):
                    await acknowledge(event, lisa_lines.STALE)
                    await remove_stale(event)
                return
        with userctx.user_scope(uid):
            if userctx.user_root().is_symlink():
                log.error("ignored symlinked user directory uid=%s", uid)
                return
            if self.public_dialogue and not delivery and not userctx.user_root().exists():
                vault.ensure_layout()
            return await self._dispatch(handler, event, data, uid)

    async def _dispatch(self, handler, event, data, uid):
        if isinstance(event, Message):
            if event.text is None:
                log.info(
                    "ignored non-text message: uid=%s kind=%s message_id=%s",
                    uid,
                    event.content_type,
                    event.message_id,
                )
                try:
                    await event.answer(lisa_lines.ATTACHMENT)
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
