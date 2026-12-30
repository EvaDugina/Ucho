"""Обзор выпуска не участвует в диалоге и уходит только владельцу."""
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage

from deploy import patch_notes

REVISION = "a27f8303" + "0" * 32
VERSION = "0.10.0"


def test_notes_group_changes_and_prefer_human_description():
    history = (
        "fix(groups): при откате сохраняются настройки бесед\0\n"
        "feat(telegram): внутреннее описание\0В /admin видны все беседы.\0"
        "Команда /send публикует текст после подтверждения.\n"
        "feat: в /admin видны все беседы.\0\n"
        "docs: обновлена инструкция по запуску\0\n"
    )
    assert patch_notes.format_notes(VERSION, history) == (
        "🍎 Яблонная обновлена · 0.10.0\n\n"
        "Что нового\n• В /admin видны все беседы.\n"
        "• Команда /send публикует текст после подтверждения.\n\n"
        "Исправления\n• При откате сохраняются настройки бесед\n\n"
        "Другие изменения\n• Обновлена инструкция по запуску"
    )


def test_large_release_fits_one_message_and_prioritizes_features():
    history = "".join(f"docs: {i} {'🍎' * 500}\0\n" for i in range(100))
    text = patch_notes.format_notes(VERSION, history + "feat: новые кнопки\0\n")
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert text.count("• ") == 8 and "Новые кнопки" in text
    assert "…" in text and "93" in text


@pytest.mark.parametrize("version", ["", REVISION, REVISION[:8], "0.9.0-2-ga27f8303", "0.10.0\nтекст"])
def test_untagged_build_omits_revision(version):
    assert patch_notes.format_notes(version, "Меню").splitlines()[0] == "🍎 Яблонная обновлена"
    assert patch_notes.format_notes(version, "").splitlines()[0] == "🍎 Яблонная запущена"


@pytest.mark.asyncio
async def test_only_owner_receives_one_plain_message(monkeypatch):
    transport = AsyncMock()
    client = Bot("1:test", session=transport)
    monkeypatch.setattr(patch_notes, "create_bot", lambda: client)
    monkeypatch.setattr(patch_notes, "OWNER_TELEGRAM_ID", 321)
    monkeypatch.setenv("UCHO_VERSION", VERSION)
    await patch_notes.notify_owner(REVISION, "feat: меню <b> & /ask\0\n")
    transport.assert_awaited_once()
    request = transport.await_args.args[1]
    assert isinstance(request, SendMessage) and request.chat_id == 321
    assert request.text.splitlines()[0] == f"🍎 Яблонная обновлена · {VERSION}"
    assert REVISION[:8] not in request.text
    assert "Меню <b> & /ask" in request.text
    assert request.parse_mode is None and request.link_preview_options.is_disabled
    transport.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_confirmation_does_not_repeat_message(monkeypatch):
    monkeypatch.setenv("UCHO_VERSION", "1.2.3")
    transport = AsyncMock(side_effect=TimeoutError())
    client = Bot("1:test", session=transport)
    monkeypatch.setattr(patch_notes, "create_bot", lambda: client)
    with pytest.raises(TimeoutError):
        await patch_notes.notify_owner(REVISION, "")
    transport.assert_awaited_once()
    assert transport.await_args.args[1].text.startswith("🍎 Яблонная запущена · 1.2.3\n")
    assert "Новых записей" in transport.await_args.args[1].text
    transport.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [-123, 0])
async def test_invalid_owner_never_sends_to_a_group(monkeypatch, chat_id):
    monkeypatch.setattr(patch_notes, "OWNER_TELEGRAM_ID", chat_id)
    monkeypatch.setattr(patch_notes, "create_bot", lambda: pytest.fail("Открыт клиент Telegram"))
    with pytest.raises(ValueError):
        await patch_notes.notify_owner(REVISION, "feat: новое меню")
