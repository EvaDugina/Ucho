"""Проверить зарегистрированное меню владельца после запуска новой сборки."""
import asyncio

from aiogram.types import BotCommandScopeChat

from bot.commands import BOT_COMMANDS
from bot.config import OWNER_TELEGRAM_ID
from bot.main import create_bot


def menu_items(commands):
    # Aiogram привязывает полученные объекты к экземпляру бота. Сравниваем видимые поля и порядок.
    return [(item.command, item.description) for item in commands]


async def verify_menu() -> None:
    scope = BotCommandScopeChat(chat_id=OWNER_TELEGRAM_ID)
    async with create_bot() as bot:
        for _ in range(30):
            if menu_items(await bot.get_my_commands(scope=scope)) == menu_items(BOT_COMMANDS):
                return
            await asyncio.sleep(2)
    raise RuntimeError("Меню Telegram расходится со списком команд")


if __name__ == "__main__":
    asyncio.run(verify_menu())
