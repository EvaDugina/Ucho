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
import os
import tempfile

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OWNER_TELEGRAM_ID", "1")
os.environ["AITUNNEL_BASE_URL"] = "https://api.aitunnel.ru/v1"
os.environ["AITUNNEL_API_KEY"] = "test-aitunnel-key"
os.environ["LLM_MODEL_DEFAULT"] = "qwen3-235b-a22b-2507"
os.environ["LLM_MODEL_FALLBACKS"] = "deepseek-v4-flash"
os.environ.pop("OPENROUTER_API_KEY", None)
# Общий на сессию временный вольт; изоляция между тестами — через уникальный uid.
os.environ["VAULT_PATH"] = tempfile.mkdtemp(prefix="ucho-test-vault-")

import pytest  # noqa: E402

from bot import userctx, vault  # noqa: E402

# Уникальный uid на каждый тест → свой подкаталог users/<uid>/ в общем вольте.
_uid_counter = itertools.count(1000)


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
