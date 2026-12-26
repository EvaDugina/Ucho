"""Единственный потребитель aiogram. Исключение прерывает polling до следующего offset."""
import logging

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError

from . import request_runtime

log = logging.getLogger(__name__)


class DurableDispatcher(Dispatcher):
    async def _process_update(self, bot, update, call_answer=True, **kwargs):
        # Штатный _process_update поглощает также ошибки диска и подтверждает вход.
        with request_runtime.defer():
            try:
                await self.feed_update(bot, update, **kwargs)
            except TelegramAPIError:
                log.exception("Telegram action failed update=%s", update.update_id)
            except Exception:
                log.exception("intake stopped before confirmation update=%s", update.update_id)
                raise
        return True
