from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot

from bot import dev, main


@pytest.fixture
def dev_env(monkeypatch):
    monkeypatch.setenv("DEV_BOT_USERNAME", "@Ucho_Test_Bot")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "check_only", "drop_ok", "expected_calls", "error"),
    [
        ("working_bot", False, True, ["getMe"], "не совпало"),
        ("ucho_test_bot", True, True, ["getMe"], None),
        ("ucho_test_bot", False, False, ["getMe", "deleteWebhook"], "сбросить очередь"),
        ("ucho_test_bot", False, True, ["getMe", "deleteWebhook", "run_bot"], None),
    ],
)
async def test_dev_gates_telegram_actions(dev_env, monkeypatch, username, check_only, drop_ok, expected_calls, error):
    calls = []

    async def request(bot, method, **kwargs):
        calls.append(method.__api_method__)
        if method.__api_method__ == "getMe":
            return SimpleNamespace(username=username)
        assert method.drop_pending_updates is True
        return drop_ok

    transport = AsyncMock(side_effect=request)
    bot = Bot("1:offline", session=transport)
    monkeypatch.setattr(dev, "_check_vault", lambda: None)
    monkeypatch.setattr(main, "create_bot", lambda: bot)
    monkeypatch.setattr(main, "run_bot", AsyncMock(side_effect=lambda _: calls.append("run_bot")))
    if error:
        with pytest.raises(dev.DevStartupError, match=error):
            await dev.run(check_only=check_only)
    else:
        await dev.run(check_only=check_only)
    assert calls == expected_calls
    transport.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_dev_requires_at_least_one_provider(dev_env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", " ")
    monkeypatch.delenv("AITUNNEL_API_KEY", raising=False)
    client = Mock()
    monkeypatch.setattr(main, "create_bot", client)
    with pytest.raises(dev.DevStartupError, match=r"OPENROUTER_API_KEY или AITUNNEL_API_KEY в корневом \.env"):
        await dev.run()
    client.assert_not_called()


def test_dev_accepts_aitunnel_only(dev_env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "  ")
    monkeypatch.setenv("AITUNNEL_API_KEY", "test-key")
    assert dev._expected_username() == "ucho_test_bot"


@pytest.mark.asyncio
async def test_dev_refuses_other_vault_before_telegram(dev_env, monkeypatch, tmp_path):
    monkeypatch.setenv("VAULT_PATH", str(tmp_path))
    client = Mock()
    monkeypatch.setattr(main, "create_bot", client)
    with pytest.raises(dev.DevStartupError, match="tmpfs"):
        await dev.run()
    client.assert_not_called()
