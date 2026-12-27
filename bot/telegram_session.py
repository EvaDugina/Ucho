"""Повторы Telegram при обрыве соединения без повторной публикации реплик."""
from __future__ import annotations

import asyncio
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import ClientDecodeError, TelegramNetworkError, TelegramServerError
from aiogram.methods import AnswerCallbackQuery, GetChatMember, GetMe, SendMessage
from aiohttp import TraceConfig

from .owner import health
from .telegram_extras import SendFolder, SendPrivateNotice

log = logging.getLogger(__name__)
DELAYS = (0.5, 1, 2, 4)


@dataclass
class _Attempt:
    connecting: bool = False
    sent: bool = False


# У polling и обработчиков общая HTTP-сессия, но разные попытки отправки.
_attempt: ContextVar[_Attempt | None] = ContextVar("telegram_attempt", default=None)


async def _connecting(session, context, params):
    if current := _attempt.get():
        current.connecting = True


async def _connected(session, context, params):
    if current := _attempt.get():
        current.connecting = False


async def _sending(session, context, params):
    if current := _attempt.get():
        current.sent = True


class TelegramSession(AiohttpSession):
    def build_form_data(self, bot, method):
        form = super().build_form_data(bot, method)
        if isinstance(method, SendPrivateNotice):
            # Проверяем именно сериализованное поле до отправки HTTP-запроса.
            expected = method.ephemeral_message_parameters
            values = [v for field, _, v in form._fields if field["name"] == "ephemeral_message_parameters"]
            if (set(expected) != {"receiver_user_id"} or len(values) != 1
                    or json.loads(values[0]) != expected):
                raise ValueError("Адресат личной просьбы не подтверждён")
        return form

    def check_response(self, bot, method, status_code, content):
        # aiogram включает всю страницу и вход Pydantic в str(ClientDecodeError).
        # Не передаём эти данные даже логгеру самого диспетчера.
        try:
            return super().check_response(bot, method, status_code, content)
        except ClientDecodeError as exc:
            reason = type(exc.original).__name__
        raise ClientDecodeError(
            f"Invalid Telegram response for {method.__api_method__} HTTP {status_code}",
            ValueError(reason), None,
        )

    async def create_session(self):
        session = await super().create_session()
        if getattr(self, "_traced", None) is not session:
            trace = TraceConfig()
            trace.on_connection_create_start.append(_connecting)
            trace.on_connection_create_end.append(_connected)
            trace.on_request_headers_sent.append(_sending)
            trace.freeze()
            session.trace_configs.append(trace)
            self._traced = session
        return session

    async def make_request(self, bot, method, timeout=None):
        try:
            return await self._request(bot, method, timeout)
        except Exception:
            if isinstance(method, (SendMessage, SendFolder, SendPrivateNotice)):
                health.record(None, delivery=True)
            raise

    async def _request(self, bot, method, timeout):
        read = isinstance(method, (GetChatMember, GetMe))
        if not read and not isinstance(method, (SendMessage, SendFolder, SendPrivateNotice, AnswerCallbackQuery)):
            return await super().make_request(bot, method, timeout)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + (timeout or self.timeout)
        for number in range(len(DELAYS) + 1):
            attempt = _Attempt()
            token = _attempt.set(attempt)
            try:
                remaining = max(0.1, deadline - loop.time())
                result = await super().make_request(bot, method, min(8, remaining) if read else remaining)
            except (ConnectionError, TimeoutError, TelegramNetworkError, TelegramServerError) as exc:
                # Сбой TLS до записи HTTP можно повторить. После отправки
                # Telegram уже мог принять текст, даже если ответ потерян.
                if not read and (attempt.sent or not attempt.connecting):
                    raise
                if number == len(DELAYS) or loop.time() + DELAYS[number] + 1 >= deadline:
                    raise
                log.warning("telegram retry %s %d %s", method.__api_method__, number + 1,
                            type(exc).__name__)
            else:
                if isinstance(method, SendMessage) and isinstance(method.chat_id, int) and method.chat_id < 0:
                    log.info("telegram group message confirmed")
                return result
            finally:
                _attempt.reset(token)
            await asyncio.sleep(DELAYS[number])
