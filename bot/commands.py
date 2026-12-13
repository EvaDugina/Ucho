"""Единое меню Telegram-команд для доверенного чата."""

from __future__ import annotations

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeChat

from .config import OWNER_TELEGRAM_ID, TELEGRAM_MINIMAL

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
