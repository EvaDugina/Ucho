"""Привязать старые номера сообщений к подтверждённому через Telegram боту."""
import argparse
import asyncio

from bot.main import create_bot
from bot.telegram_ids import bind_legacy


async def bind(username: str) -> None:
    async with create_bot() as bot:
        account = await bot.get_me()
    if not account.username or account.username.casefold() != username.lstrip("@").casefold():
        raise ValueError("Имя действующего бота не совпадает с указанным")
    bind_legacy(account.id)
    print(f"Исторические сообщения привязаны к @{account.username} (ID {account.id})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", help="@username старого бота")
    asyncio.run(bind(parser.parse_args().username))
