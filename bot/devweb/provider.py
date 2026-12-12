"""Проверка связи и безопасные сообщения об ошибках только для dev-студии."""
from __future__ import annotations

import asyncio
import socket
import ssl
import time

import httpx
from openai import APIConnectionError, APITimeoutError

from ..config import LLM_PROVIDER_NAME


class StudioTransport(httpx.AsyncHTTPTransport):
    """У адресов одного домена может различаться доступность TLS из Docker."""

    def __init__(self):
        super().__init__()
        self.preferred = None

    async def handle_async_request(self, request):
        host = request.url.host
        if host != "api.aitunnel.ru" or request.url.scheme != "https":
            return await super().handle_async_request(request)
        try:
            rows = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                host, 443, type=socket.SOCK_STREAM), 5)
        except TimeoutError as exc:
            raise httpx.ConnectTimeout("DNS", request=request) from exc
        except OSError as exc:
            raise httpx.ConnectError("DNS", request=request) from exc
        addresses = list(dict.fromkeys(row[4][0] for row in rows))
        addresses.sort(key=lambda addr: addr != self.preferred)
        for addr in addresses[:3]:
            # Host и SNI остаются исходными. Проверка сертификата обязательна.
            target = httpx.Request(request.method, request.url.copy_with(host=addr),
                                   headers=request.headers, stream=request.stream,
                                   extensions={**request.extensions, "sni_hostname": host})
            try:
                response = await super().handle_async_request(target)
            except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                # На этапе подключения тело ещё не отправлено. Read/Write не повторяем.
                last = exc
                continue
            self.preferred = addr
            return response
        if not addresses:
            raise httpx.ConnectError("DNS", request=request)
        raise last


def web_client_options(timeout):
    limits = httpx.Timeout(timeout, connect=min(5.0, timeout))
    return {"http_client": httpx.AsyncClient(transport=StudioTransport(), timeout=limits),
            "timeout": limits, "max_retries": 0}


def failure(exc):
    """В браузер не передаём исключения SDK, заголовки и тела запросов."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    code = error.get("code") or error.get("type") if isinstance(error, dict) else None
    if status in (401, 403):
        return "auth", "Провайдер отклонил доступ. Проверь ключ и права на модель."
    if status == 402 or code == "insufficient_quota":
        return "balance", "Недостаточно средств или исчерпана квота. Проверь баланс у провайдера."
    if status == 429:
        return "rate", "Слишком много запросов. Подожди и попробуй снова."
    if status in (404, 410) or code in ("model_not_found", "invalid_model"):
        return "model", "Модель недоступна. Проверь её название или выбери другую."
    if status and status >= 500:
        return "outage", "Сервис провайдера временно недоступен. Попробуй позже."
    if status:
        return "request", f"Провайдер отклонил запрос (HTTP {status}). Проверь параметры модели."
    causes = []
    while exc is not None and len(causes) < 8:
        causes.append(exc)
        exc = exc.__cause__ or exc.__context__
    if any(isinstance(e, socket.gaierror) or
           (isinstance(e, httpx.ConnectError) and e.args == ("DNS",)) for e in causes):
        return "dns", "Не удалось найти адрес API. Проверь DNS и подключение к сети."
    if any(isinstance(e, ssl.SSLError) for e in causes):
        return "tls", "Не удалось установить защищённое соединение. Проверь сертификаты и VPN."
    if any(isinstance(e, (TimeoutError, httpx.TimeoutException, APITimeoutError)) for e in causes):
        return "timeout", "Время ожидания истекло. Проверь связь с API и маршруты VPN."
    if any(isinstance(e, (APIConnectionError, httpx.TransportError, OSError)) for e in causes):
        return "network", "Нет соединения с API. Проверь интернет и настройки VPN."
    return "response", "Не удалось обработать ответ модели. Проверь формат в инспекторе."


async def probe(client):
    start = time.monotonic()
    info = {"provider": LLM_PROVIDER_NAME, "ok": False}
    if client is None:
        return {**info, "code": "key", "detail": "В dev-контейнере нет ключа провайдера."}
    try:
        # Только запрос каталога, без генераций, записей дневника и пользовательского текста.
        for attempt in (1, 2):
            info["attempts"] = attempt
            try:
                page = await asyncio.wait_for(client.models.list(), 18)
                break
            except Exception as exc:
                code, _ = failure(exc)
                if attempt == 2 or code not in {"dns", "network", "timeout", "outage"}:
                    raise
                info["firstError"] = code
                await asyncio.sleep(.3)
        info.update(ok=True, code="ok", detail="Каталог моделей доступен. Генерация не запускалась.",
                    models=[m.id for m in page.data])
    except Exception as exc:
        code, detail = failure(exc)
        if code == "model":
            detail = "Провайдер ответил, но каталог моделей по этому адресу недоступен."
        info.update(code=code, detail=detail)
    return {**info, "ms": round((time.monotonic() - start) * 1000)}
