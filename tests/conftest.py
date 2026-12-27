"""Общие фикстуры тестов.

КРИТИЧНО: env-переменные выставляются ДО импорта пакета ``bot`` — ``config.py``
читает их на этапе импорта (``VAULT_PATH``, ``TELEGRAM_BOT_TOKEN``,
``OWNER_TELEGRAM_ID``), а ``userctx``/``vault`` биндят ``VAULT_PATH`` к себе при
импорте. Поэтому conftest подменяет окружение на уровне модуля, до любого
``from bot import ...`` (conftest импортируется pytest-ом раньше тест-модулей).

Тесты гоняются только в Docker (правило репозитория).
"""
from __future__ import annotations

import itertools
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Существующий контракт полного режима. Сокращённое меню проверяется в тестах Telegram отдельно.
os.environ["TELEGRAM_MINIMAL"] = "0"
os.environ["TELEGRAM_BOT_TOKEN"] = "1:offline"
os.environ.setdefault("OWNER_TELEGRAM_ID", "1")
os.environ["AITUNNEL_BASE_URL"] = "https://api.aitunnel.ru/v1"
os.environ["AITUNNEL_API_KEY"] = "test-aitunnel-key"
os.environ["LLM_MODEL_DEFAULT"] = "gemini-3.8-flash"
os.environ["LLM_MODEL_FALLBACKS"] = "gemini-3.7-flash"
os.environ.pop("OPENROUTER_API_KEY", None)
# Общий на сессию временный вольт; изоляция между тестами — через уникальный uid.
os.environ["VAULT_PATH"] = tempfile.mkdtemp(prefix="ucho-test-vault-")

import pytest  # noqa: E402

from bot import userctx, vault  # noqa: E402

# Уникальный uid на каждый тест → свой подкаталог users/<uid>/ в общем вольте.
_uid_counter = itertools.count(1000)


@pytest.fixture
def old_dialogue_marks(monkeypatch):
    """Собрать незавершённое письмо в формате прошлой версии до проверки восстановления."""
    from bot import formatting

    def resolve_old(result, mode):
        assert mode == "reaction"
        return formatting.resolve(result["text"], result.get("spans", []), "free")

    with monkeypatch.context() as previous:
        previous.setattr(formatting, "for_result", resolve_old)
        yield previous


@pytest.fixture(autouse=True)
def waiting_form(monkeypatch):
    # Проверки доставки считают части по ID. Случайную подачу проверяем отдельно.
    from bot.services import waiting_messages
    monkeypatch.setattr(waiting_messages, "choose_form", lambda: "terminal")


@pytest.fixture
def as_user() -> int:
    """Выставить уникального пользователя и создать его файловый layout.

    Возвращает uid. Каждый тест получает чистое поддерево ``users/<uid>/`` —
    данные тестов не пересекаются.
    """
    uid = next(_uid_counter)
    userctx.set_user(uid)
    vault.ensure_layout()
    return uid


@pytest.fixture(autouse=True)
def offline_mask_selector(monkeypatch):
    """Сервисные тесты не обращаются к сети; выборщик LLM проверяется отдельно."""
    from bot.services import voice_service
    from bot.voice import MaskProposal

    async def select(**kwargs):
        return MaskProposal(mask="lunar", reason="insufficient_context", evidence="")

    monkeypatch.setattr(voice_service, "select_mask", select)


@pytest.fixture(autouse=True)
def weather_http(monkeypatch):
    """Имитируем только HTTP-транспорт погоды, включая запросы из тестовой студии."""
    from bot.services import garden_weather

    data = {"latitude": 59.9375, "longitude": 30.3125, "current_units": {
        "temperature_2m": "°C", "apparent_temperature": "°C", "precipitation": "mm", "wind_speed_10m": "m/s",
    }, "current": {
        "time": "2026-12-12T17:15", "is_day": 0, "weather_code": 71,
        "temperature_2m": -2.4, "apparent_temperature": -7.1, "precipitation": 0.1,
        "wind_speed_10m": 3.2,
    }}
    response = SimpleNamespace(status=200, json=AsyncMock(return_value=data))
    client = MagicMock()
    client.get.return_value.__aenter__.return_value = response
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = client
    monkeypatch.setattr(garden_weather, "ClientSession", factory)
    return SimpleNamespace(factory=factory, get=client.get, response=response, data=data)


@pytest.fixture
def stub_completion(monkeypatch):
    """Подменить транспорт, оставив штатную проверку схем и повтор."""
    from bot import llm
    from bot.llm_schema import Completion

    def install(respond):
        async def complete(task, messages, temperature):
            data = await respond(task, messages, temperature=temperature)
            return Completion(json.dumps(data, ensure_ascii=False), "test")

        monkeypatch.setattr(llm, "_completion", complete)
    return install
