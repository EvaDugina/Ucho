"""Единое меню Telegram-команд для доверенного чата."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import BotCommand, BotCommandScopeChat

from .config import OWNER_TELEGRAM_ID, TELEGRAM_MINIMAL

log = logging.getLogger(__name__)
MENU_NETWORK_ERRORS = (ConnectionError, TimeoutError, TelegramNetworkError, TelegramServerError)

STUDIO_COMMANDS = [
    BotCommand(command="pebble", description="Бросить камень"),
    BotCommand(command="telo", description="Получить миниатюру Лизы"),
    BotCommand(command="mylouvre", description="Выбрать место для сада Лизы"),
    BotCommand(command="whereismylouvre", description="Где живёт Лиза"),
    BotCommand(command="ask", description="Задать вопрос по теме или затравке"),
    BotCommand(command="mirror", description="Разбор всего дневника"),
    BotCommand(command="leta", description="Удалить дневник (снимки хранятся до ротации)"),
    BotCommand(command="help", description="Подсказка по командам"),
    BotCommand(command="start", description="Начать работу с ботом"),
]


MINIMAL_COMMANDS = [
    BotCommand(command="cleancontext", description="Начать разговор с чистого листа"),
    BotCommand(command="dnevnik", description="Прочитать дневник Лизы"),
    BotCommand(command="collection", description="Посмотреть коллекцию Лизы"),
]
BOT_COMMANDS = MINIMAL_COMMANDS if TELEGRAM_MINIMAL else STUDIO_COMMANDS


async def set_owner_commands(bot: Bot) -> None:
    await bot.set_my_commands(commands=BOT_COMMANDS, scope=BotCommandScopeChat(chat_id=OWNER_TELEGRAM_ID))


async def setup_commands(bot: Bot) -> None:
    # Области Telegram независимы. Сбой одной не должен оставлять другую без обновления.
    await _update_menu("default", bot.delete_my_commands)
    await _update_menu("owner", lambda: set_owner_commands(bot))


async def _update_menu(scope: str, update: Callable[[], Awaitable]) -> None:
    for attempt in range(1, 4):
        try:
            async with asyncio.timeout(10):
                await update()
            return
        except (TelegramRetryAfter, *MENU_NETWORK_ERRORS) as exc:
            delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else attempt
            if attempt == 3 or delay > 5:
                log.error("Не удалось обновить меню %s (%s)", scope, type(exc).__name__)
                return
            log.warning("Повтор обновления меню %s (%s)", scope, type(exc).__name__)
            await asyncio.sleep(delay)
        except Exception as exc:
            # Сбой регистрации не должен останавливать приём сообщений.
            log.error("Не удалось обновить меню %s (%s)", scope, type(exc).__name__)
            return
