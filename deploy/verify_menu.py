"""Проверить меню владельца, личных чатов и общую область после запуска сборки."""
import asyncio

from aiogram.types import BotCommandScopeAllPrivateChats, BotCommandScopeChat

from bot.commands import BOT_COMMANDS, MENU_NETWORK_ERRORS, PUBLIC_COMMANDS
from bot.config import OWNER_TELEGRAM_ID
from bot.main import create_bot


def menu_items(commands):
    # Aiogram привязывает полученные объекты к экземпляру бота. Сравниваем видимые поля и порядок.
    return [(item.command, item.description) for item in commands]


async def verify_menu() -> None:
    scope = BotCommandScopeChat(chat_id=OWNER_TELEGRAM_ID)
    async with create_bot() as bot:
        for attempt in range(30):
            try:
                async with asyncio.timeout(12):
                    owner = await bot.get_my_commands(scope=scope)
                    private = await bot.get_my_commands(scope=BotCommandScopeAllPrivateChats())
                    if (menu_items(owner) == menu_items(BOT_COMMANDS)
                            and menu_items(private) == menu_items(PUBLIC_COMMANDS)
                            and not await bot.get_my_commands()):
                        return
            except MENU_NETWORK_ERRORS as exc:
                if attempt == 29:
                    raise RuntimeError("Telegram недоступен для проверки меню") from exc
            await asyncio.sleep(2)
    raise RuntimeError("Меню Telegram расходится со списком команд")


if __name__ == "__main__":
    asyncio.run(verify_menu())
