"""Раздельное меню Telegram для личных чатов и владельца."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat

from .config import OWNER_TELEGRAM_ID

log = logging.getLogger(__name__)
MENU_NETWORK_ERRORS = (ConnectionError, TimeoutError, TelegramNetworkError, TelegramServerError)
PEBBLE = BotCommand(command="pebble", description="Бросить камень")
PUBLIC_COMMANDS = [PEBBLE]

# Совместимость с архивным редактором. Меню действующего бота ниже.
STUDIO_COMMANDS = [
    PEBBLE,
    BotCommand(command="ask", description="Задать вопрос по теме или затравке"),
    BotCommand(command="mirror", description="Разбор всего дневника"),
    BotCommand(command="leta", description="Удалить дневник (снимки хранятся до ротации)"),
    BotCommand(command="help", description="Подсказка по командам"),
    BotCommand(command="start", description="Начать работу с ботом"),
]


LISA_COMMANDS = [
    BotCommand(command="liza", description="Выбрать контекст записи Лизы"),
    BotCommand(command="poem", description="Визуальная поэзия"),
    BotCommand(command="ask", description="Попросить Лизу задать вопрос"),
    PEBBLE,
]

BOT_COMMANDS = [
    *LISA_COMMANDS,
    BotCommand(command="send", description="Подготовить публикацию в беседы"),
    BotCommand(command="admin", description="Управление беседами и состояние бота"),
    BotCommand(command="waiting", description="Сочинить одну находку из личных файлов Лизы"),
]


async def set_owner_commands(bot: Bot) -> None:
    await bot.set_my_commands(commands=BOT_COMMANDS, scope=BotCommandScopeChat(chat_id=OWNER_TELEGRAM_ID))


async def setup_commands(bot: Bot) -> None:
    # Области Telegram независимы. Сбой одной не должен оставлять другую без обновления.
    await _update_menu("default", bot.delete_my_commands)
    await _update_menu("private", lambda: bot.set_my_commands(
        commands=PUBLIC_COMMANDS, scope=BotCommandScopeAllPrivateChats(),
    ))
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
