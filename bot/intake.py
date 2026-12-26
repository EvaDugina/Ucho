"""Единственный потребитель aiogram. Исключение прерывает polling до следующего offset."""
import logging

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError

from . import config, request_runtime
from .services import dialogue_pause

log = logging.getLogger(__name__)


class DurableDispatcher(Dispatcher):
    async def _process_update(self, bot, update, call_answer=True, **kwargs):
        # Штатный _process_update поглощает также ошибки диска и подтверждает вход.
        if update.message and dialogue_pause.intercept(bot, update.message):
            return True
        query = update.callback_query
        if (query and query.message and query.message.chat.type == "private"
                and dialogue_pause.paused(bot.id, query.message.chat.id)
                and not (query.from_user.id == config.OWNER_TELEGRAM_ID
                         and (query.data or "").startswith("own:"))):
            return True
        with request_runtime.defer():
            try:
                await self.feed_update(bot, update, **kwargs)
            except TelegramAPIError:
                log.exception("Telegram action failed update=%s", update.update_id)
            except Exception:
                log.exception("intake stopped before confirmation update=%s", update.update_id)
                raise
        return True
