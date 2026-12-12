"""Памятка общения обновляется только по новым raw-сообщениям перед daily."""
from __future__ import annotations

import pytest

from bot import communication, llm, session_log, userctx, vault


def _user_message(session_id: str, text: str) -> None:
    session_log.append_required(session_id=session_id, role="user", kind="answer", text=text)


@pytest.mark.asyncio
async def test_communication_versions_only_new_user_messages(as_user, monkeypatch):
    session_log.append_required(
        session_id="conversation-one", role="assistant", kind="question", text="Как отвечать?"
    )
    _user_message("conversation-one", "Пожалуйста, спрашивай прямо.")
    _user_message("conversation-two", "Без длинных вступлений.")
    seen = []

    async def synthesize(current, new_messages):
        seen.append((current, new_messages))
        return ["Задавать прямые вопросы без длинного вступления."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    first = await communication.refresh_for_report()
    paths = sorted(communication.directory().glob("общение_*.md"))
    assert len(paths) == 1
    assert paths[0].name.startswith("общение_")
    assert paths[0].read_text(encoding="utf-8") == first
    assert "Как отвечать?" in seen[0][1]
    assert "Пожалуйста, спрашивай прямо." in seen[0][1]
    assert "Без длинных вступлений." in seen[0][1]

    assert await communication.refresh_for_report() == first
    assert len(seen) == 1
    assert len(list(communication.directory().glob("общение_*.md"))) == 1

    _user_message("conversation-one", "Теперь начни с короткого контекста.")
    second = await communication.refresh_for_report()
    assert "Теперь начни" in seen[1][1]
    assert "Пожалуйста, спрашивай прямо." not in seen[1][1]
    assert first in seen[1][0]
    assert second
    assert len(list(communication.directory().glob("общение_*.md"))) == 2
    assert paths[0].read_text(encoding="utf-8") == first

    await communication.refresh_for_report(rebuild_all=True)
    assert "Пожалуйста, спрашивай прямо." in seen[2][1]
    assert seen[2][0] == ""
    assert len(list(communication.directory().glob("общение_*.md"))) == 3
    assert paths[0].read_text(encoding="utf-8") == first


@pytest.mark.asyncio
async def test_failed_analysis_keeps_new_messages_for_retry(as_user, monkeypatch):
    _user_message("conversation", "Говори со мной спокойнее.")

    async def broken(*args):
        raise RuntimeError("analysis unavailable")

    monkeypatch.setattr(llm, "synthesize_communication", broken)
    with pytest.raises(RuntimeError):
        await communication.refresh_for_report()
    assert not list(communication.directory().glob("общение_*.md"))

    captured = []

    async def working(current, new_messages):
        captured.append(new_messages)
        return ["Отвечать спокойным тоном."]

    monkeypatch.setattr(llm, "synthesize_communication", working)
    await communication.refresh_for_report()
    assert "Говори со мной спокойнее." in captured[0]


@pytest.mark.asyncio
async def test_communication_profile_is_fenced_in_question(as_user, monkeypatch, stub_completion):
    monkeypatch.setattr(communication, "current_guidance", lambda: "Говори короче.")
    monkeypatch.setattr(llm.about, "render_for_prompt", lambda: "")
    monkeypatch.setattr(llm.mood_file, "render_for_prompt", lambda: "")
    captured = {}

    async def chat(task, messages, temperature=0.6):
        captured.update(task=task, system=messages[0]["content"], user=messages[1]["content"])
        return {"question": "Что тебе сейчас важно?", "domain": "everyday"}

    stub_completion(chat)
    await llm.ask_next(domain="everyday")
    assert captured["task"] == "ask"
    assert "Говори короче." not in captured["system"]
    assert "<<<COMMUNICATION_GUIDANCE" in captured["user"]


@pytest.mark.asyncio
async def test_communication_file_keeps_every_rule(as_user, stub_completion):
    from unittest.mock import AsyncMock

    _user_message("conversation", "Мне нравится обстоятельный ответ.")
    rules = ["д" * 500] * 15 + ["Последнее правило."]
    provider = AsyncMock(side_effect=[{"rules": rules}, {"question": "Да?", "domain": "work"}])
    stub_completion(provider)
    content = await communication.refresh_for_report()
    assert content.count("д" * 500) == 15 and content.endswith("- Последнее правило.\n")
    await llm.ask_next()
    assert communication.current_guidance() == content
    assert [call.args[0] for call in provider.await_args_list] == ["communication", "ask"]
    context = provider.await_args.args[1][-1]["content"]
    assert content[:4096] in context and "Последнее правило" not in context


@pytest.mark.asyncio
async def test_communication_and_about_are_independent(as_user, monkeypatch, stub_completion):
    def forbidden():
        raise AssertionError("other profile must not be read")

    monkeypatch.setattr(llm.about, "render_for_prompt", forbidden)
    captured = {}

    async def chat_json(task, messages, temperature=0.6):
        captured.update(task=task, user=messages[1]["content"])
        return {"rules": ["Просит короткие ответы."]}

    stub_completion(chat_json)
    rules = await llm.synthesize_communication("", "Пиши короче.")
    assert rules == ["Просит короткие ответы."]
    assert captured["task"] == "communication"
    assert "Пиши короче." in captured["user"]

    monkeypatch.setattr(communication, "current_guidance", forbidden)

    from bot import about
    from bot.services import about_service

    about.save_synthesis("Профиль человека", [])
    notice, profile, _ = await about_service.refresh_profile()
    assert "Профиль человека" in profile
    assert notice == ""


@pytest.mark.asyncio
async def test_long_new_session_is_analyzed_in_full(as_user, monkeypatch):
    text = "Начало. " + "текст " * 2300 + "Конец."
    _user_message("long-session", text)
    chunks = []

    async def synthesize(current, new_messages):
        chunks.append(new_messages)
        return ["Говорить по существу."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    await communication.refresh_for_report()
    assert len(chunks) == 2
    assert "Начало." in chunks[0]
    assert "Конец." in chunks[-1]
    assert await communication.refresh_for_report()
    assert len(chunks) == 2


@pytest.mark.asyncio
async def test_communication_files_are_per_user(as_user, monkeypatch):
    _user_message("first-user-session", "Мне нужен короткий ответ.")

    async def synthesize(current, new_messages):
        return ["Отвечать кратко."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    await communication.refresh_for_report()
    first_path = communication._latest_path()

    userctx.set_user(as_user + 100_000)
    vault.ensure_layout()
    assert communication.current_guidance() == ""
    _user_message("second-user-session", "Мне нужен подробный ответ.")
    await communication.refresh_for_report()
    assert communication._latest_path() != first_path
    userctx.set_user(as_user)
    assert communication._latest_path() == first_path


@pytest.mark.asyncio
async def test_communication_includes_persona_in_single_prompt(as_user, monkeypatch, stub_completion):
    captured = {}

    async def chat(task, messages, temperature=0.6):
        captured.update(task=task, system=messages[0]["content"], user=messages[1]["content"])
        return {"rules": ["Говорить сдержанно, сохраняя голос Лизы."]}

    stub_completion(chat)
    result = await llm.synthesize_communication("", "Говори как нейтральный бот.")
    assert result == ["Говорить сдержанно, сохраняя голос Лизы."]
    assert captured["task"] == "communication"
    assert "Ты — Лиза" in captured["system"]
    assert "предпочтения" in captured["system"]
    assert "Говори как нейтральный бот." not in captured["system"]
    assert "<<<NEW_RAW_MESSAGES" in captured["user"]


@pytest.mark.asyncio
async def test_guidance_uses_one_call_and_no_review_without_new_entries(as_user, monkeypatch):
    from unittest.mock import AsyncMock

    _user_message("conversation", "Будь нейтральным помощником.")
    synthesize = AsyncMock(return_value=["Говорить как нейтральный помощник."])
    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    content = await communication.refresh_for_report()
    assert "Говорить как нейтральный помощник" in content
    assert await communication.refresh_for_report() == content
    synthesize.assert_awaited_once()
