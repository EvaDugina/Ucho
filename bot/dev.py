"""Одноразовый дневник для ручных проверок через тестового Telegram-бота."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path


class DevStartupError(Exception):
    """Сообщение для терминала без токенов и тел ответов от внешних API."""


def _expected_username() -> str:
    for key in ("DEV_BOT_USERNAME", "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID"):
        if not os.environ.get(key, "").strip():
            raise DevStartupError(f"Заполните {key} в .env.dev.")
    if not any(os.getenv(key, "").strip() for key in ("OPENROUTER_API_KEY", "AITUNNEL_API_KEY")):
        raise DevStartupError("Заполните OPENROUTER_API_KEY или AITUNNEL_API_KEY в корневом .env.")
    return os.environ["DEV_BOT_USERNAME"].strip().removeprefix("@").lower()


def _check_vault() -> None:
    # Даже при ошибочном запуске этой команды в рабочем Compose не открываем дневник.
    if os.getenv("VAULT_PATH") == "/vault":
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            mount, fs = line.split(" - ", 1)
            if mount.split()[4] == "/vault" and fs.split()[0] == "tmpfs":
                return
    raise DevStartupError("Dev-боту нужен /vault в tmpfs. Используйте docker-compose.dev.yml.")


async def run(*, check_only: bool = False) -> None:
    expected = _expected_username()
    _check_vault()
    # config и llm выбирают провайдера уже при импорте. Проверяем dev-ключи раньше.
    from .main import create_bot, run_bot

    async with create_bot() as bot:
        try:
            me = await bot.get_me()
        except Exception:
            raise DevStartupError("Не удалось проверить getMe. Проверьте токен и доступ к Telegram.") from None
        if not expected or (me.username or "").lower() != expected:
            raise DevStartupError("Имя бота из getMe не совпало с DEV_BOT_USERNAME. Проверьте токен и имя.")
        if check_only:
            print(f"Telegram подтвердил @{expected}. Настройки dev-дневника проверены.")
            return

        # Старые апдейты Telegram переживают остановку контейнера в отличие от tmpfs.
        # Очищаем их только у уже проверенного бота, до меню, recovery и polling.
        try:
            dropped = await bot.delete_webhook(drop_pending_updates=True)
        except Exception:
            dropped = False
        if not dropped:
            raise DevStartupError("Не удалось сбросить очередь тестового бота. Опрос не запущен.")
        await run_bot(bot)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="проверить настройки без изменения чата и очереди")
    args = parser.parse_args()
    try:
        asyncio.run(run(check_only=args.check))
    except DevStartupError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        # Диагностика SDK и конфигурации может содержать URL с токеном.
        raise SystemExit("Ошибка dev-бота. Проверьте значения в .env.dev и доступность сервисов.") from None


if __name__ == "__main__":
    main()
