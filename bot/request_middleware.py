"""Запуск только распознанных и допустимых действий через отменяемые задачи."""
import logging

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from . import model_context, request_runtime, userctx
from .config import DOMAINS
from .validation import safe_user_text

log = logging.getLogger(__name__)


class RequestMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        name = data["handler"].callback.__name__
        guard = None
        if model_context.minimal():
            if isinstance(event, CallbackQuery):
                if name == "cb_book":
                    return await handler(event, data)
                if name != "cb_voice":
                    return await event.answer("Действие недоступно", show_alert=True)
            elif name not in {"cmd_cleancontext", "cmd_book", "on_text"}:
                return await event.answer("Доступны /cleancontext, /dnevnik и /collection.")
            elif name != "on_text" and data["command"].args:
                return await event.answer("Отправь команду отдельно, без дополнительного текста.")
            elif name == "cmd_book":
                if data["command"].command == "collection":
                    return await handler(event, data)

                def guard():
                    return True
        # Точка завершает /mylouvre. Незапрошенная точка не должна отменять генерацию.
        if name in {"unknown_command", "unavailable_action", "on_louvre_location"}:
            return await handler(event, data)
        prepare = None
        if isinstance(event, Message):
            if name == "cmd_cleancontext":
                from .services import telegram_voices

                async def prepare():
                    return await telegram_voices.clean_context(event)

            if name == "on_text":
                clean, _ = safe_user_text(event.text or "")
                if not clean:
                    return await handler(event, data)
                from .handlers import prepare_text_request

                async def prepare():
                    return await prepare_text_request(event, clean)
            identity = f"message:{event.message_id}"
        elif isinstance(event, CallbackQuery) and name == "cb_voice":
            from .services import telegram_voices

            def guard():
                return telegram_voices.valid_choice(event)

            identity = f"callback:{event.id}"
        elif isinstance(event, CallbackQuery):
            value = (event.data or "").split(":", 1)[-1]
            if name != "cb_ask_domain" or value not in {*DOMAINS, "any"}:
                return await handler(event, data)
            record = request_runtime.bot_state(request_runtime.load_state(), event.bot.id)
            if "ask_menu_id" in record and (
                event.message is None or event.message.message_id != record["ask_menu_id"]
            ):
                return await event.answer("Действие недоступно", show_alert=True)
            identity = f"callback:{event.id}"
        else:
            return await handler(event, data)
        active = model_context.experiment.get()
        resume = bool(active and getattr(active, "is_retry", False))
        if resume and prepare is not None:
            async def prepare():
                return active.retry_prepared
        try:
            admitted = await request_runtime.run(
                event.bot, userctx.current_uid(), identity,
                lambda: handler(event, data), prepare=prepare, resume=resume, guard=guard,
            )
            if not admitted and name == "cb_voice":
                return await event.answer("Действие недоступно")
            if not admitted and name == "cmd_book":
                return await event.answer("Дождись ответа Лизы и повтори /dnevnik.")
        except Exception:
            log.exception("request admission failed")
            await event.bot.send_message(userctx.current_uid(), request_runtime.FAILURE_MESSAGE)
