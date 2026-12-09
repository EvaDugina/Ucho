"""Единое меню Telegram-команд для доверенного чата."""

from __future__ import annotations

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeChat

BOT_COMMANDS = [
    BotCommand(command="pebble", description="Бросить камень"),
    BotCommand(command="ucho", description="Свободная заметка: /ucho <текст>"),
    BotCommand(command="ask", description="Задать вопрос: /ask [тема]"),
    BotCommand(command="mirror", description="Разбор всего дневника"),
    BotCommand(command="leta", description="Удалить личные данные"),
    BotCommand(command="help", description="Подсказка по командам"),
    BotCommand(command="start", description="Начать работу с ботом"),
]

ADMIN_COMMANDS = [
    BotCommand(command="upload", description="Добавить книгу в общую библиотеку"),
    BotCommand(command="sea", description="Выбрать книгу для вопроса"),
]


async def set_chat_commands(bot: Bot, chat_id: int, *, owner: bool) -> None:
    commands = BOT_COMMANDS + ADMIN_COMMANDS if owner else []
    await bot.set_my_commands(commands=commands, scope=BotCommandScopeChat(chat_id=chat_id))
