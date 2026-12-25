"""Настоящий HTTP-клиент с локальным Bot API и моделированием обрывов до и после POST."""
import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiohttp import web

from bot import telegram_session
from bot.telegram_session import TelegramSession


@pytest_asyncio.fixture
async def api(monkeypatch):
    monkeypatch.setattr(telegram_session, "DELAYS", (0, 0, 0, 0))
    calls = []
    responses = []

    async def handle(request):
        await request.read()
        calls.append(request.match_info["method"])
        if responses:
            code = responses.pop(0)
            if code == 0:
                request.transport.close()
                return web.Response()
            return web.json_response(
                dict(ok=False, error_code=code, description="error",
                     parameters={"retry_after": 30} if code == 429 else {}),
                status=code,
            )
        user = dict(id=1, is_bot=True, first_name="Лиза")
        result = {
            "getChatMember": dict(status="member", user=user),
            "getMe": user,
            "sendMessage": dict(message_id=5, date=1, chat=dict(id=-123, type="group")),
            "answerCallbackQuery": True,
        }
        return web.json_response(dict(ok=True, result=result[calls[-1]]))

    app = web.Application()
    app.router.add_post("/{bot}/{method}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        session = TelegramSession(api=TelegramAPIServer.from_base(url))
        async with Bot("1:offline", session=session) as bot:
            yield bot, calls, responses
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["getChatMember", "sendMessage", "answerCallbackQuery"])
async def test_proxy_reset_before_post(api, monkeypatch, method, caplog):
    bot, calls, _ = api
    connector = (await bot.session.create_session()).connector
    connect = connector._create_connection
    failures = [ConnectionResetError("secret-proxy"), TimeoutError()]

    async def reset_twice(*args, **kwargs):
        if failures:
            raise failures.pop(0)
        return await connect(*args, **kwargs)

    monkeypatch.setattr(connector, "_create_connection", reset_twice)
    if method == "getChatMember":
        assert (await bot.get_chat_member(-123, 1)).status == "member"
    elif method == "sendMessage":
        assert (await bot.send_message(-123, "Привет")).message_id == 5
    else:
        assert await bot.answer_callback_query("123")
    assert calls == [method]
    assert "secret-proxy" not in caplog.text and "Привет" not in caplog.text


@pytest.mark.asyncio
async def test_reads_survive_uncertain_response_and_server_error(api):
    bot, calls, responses = api
    responses.extend([0, 502])
    assert (await bot.get_chat_member(-123, 1)).status == "member"
    assert calls == ["getChatMember"] * 3


@pytest.mark.asyncio
async def test_no_duplicate_after_post(api):
    bot, calls, responses = api
    responses.append(0)
    with pytest.raises(TelegramNetworkError):
        await bot.send_message(-123, "Привет")
    assert calls == ["sendMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [(400, TelegramBadRequest), (429, TelegramRetryAfter)])
async def test_api_refusal_is_not_retried(api, status, error):
    bot, calls, responses = api
    responses.append(status)
    with pytest.raises(error):
        await bot.get_chat_member(-123, 1)
    assert calls == ["getChatMember"]


@pytest.mark.asyncio
async def test_retry_limit_and_cancellation(api, monkeypatch):
    bot, calls, _ = api
    connector = (await bot.session.create_session()).connector
    connect = AsyncMock(side_effect=ConnectionResetError())
    monkeypatch.setattr(connector, "_create_connection", connect)
    with pytest.raises(ConnectionResetError):
        await bot.get_me()
    assert connect.await_count == 5 and not calls
    connect.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await bot.get_chat_member(-123, 1)
    assert connect.await_count == 6
