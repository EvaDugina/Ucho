"""Памятка общения обновляется только по новым raw-сообщениям перед daily."""
from __future__ import annotations

import pytest

from bot import communication, llm, session_log, userctx, vault
from bot.services import daily_service


def _user_message(session_id: str, text: str) -> None:
    session_log.append_required(session_id=session_id, role="user", kind="answer", text=text)


@pytest.fixture
def approve_persona(monkeypatch):
    async def approve(rules):
        return rules

    monkeypatch.setattr(llm, "validate_communication_rules", approve)


@pytest.mark.asyncio
async def test_communication_versions_only_new_user_messages(as_user, monkeypatch, approve_persona):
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
    first = await communication.refresh_before_daily()
    paths = sorted(communication.directory().glob("общение_*.md"))
    assert len(paths) == 1
    assert paths[0].name.startswith("общение_")
    assert paths[0].read_text(encoding="utf-8") == first
    assert paths[0].stat().st_size <= communication.MAX_MARKDOWN_BYTES
    assert "Как отвечать?" in seen[0][1]
    assert "Пожалуйста, спрашивай прямо." in seen[0][1]
    assert "Без длинных вступлений." in seen[0][1]

    assert await communication.refresh_before_daily() == first
    assert len(seen) == 1
    assert len(list(communication.directory().glob("общение_*.md"))) == 1

    _user_message("conversation-one", "Теперь начни с короткого контекста.")
    second = await communication.refresh_before_daily()
    assert "Теперь начни" in seen[1][1]
    assert "Пожалуйста, спрашивай прямо." not in seen[1][1]
    assert first in seen[1][0]
    assert second
    assert len(list(communication.directory().glob("общение_*.md"))) == 2
    assert paths[0].read_text(encoding="utf-8") == first

    await communication.refresh_before_daily(rebuild_all=True)
    assert "Пожалуйста, спрашивай прямо." in seen[2][1]
    assert seen[2][0] == ""
    assert len(list(communication.directory().glob("общение_*.md"))) == 3
    assert paths[0].read_text(encoding="utf-8") == first


@pytest.mark.asyncio
async def test_failed_analysis_keeps_new_messages_for_retry(as_user, monkeypatch, approve_persona):
    _user_message("conversation", "Говори со мной спокойнее.")

    async def broken(*args):
        raise RuntimeError("analysis unavailable")

    monkeypatch.setattr(llm, "synthesize_communication", broken)
    with pytest.raises(RuntimeError):
        await communication.refresh_before_daily()
    assert not list(communication.directory().glob("общение_*.md"))

    captured = []

    async def working(current, new_messages):
        captured.append(new_messages)
        return ["Отвечать спокойным тоном."]

    monkeypatch.setattr(llm, "synthesize_communication", working)
    await communication.refresh_before_daily()
    assert "Говори со мной спокойнее." in captured[0]


@pytest.mark.asyncio
async def test_daily_question_waits_for_communication_analysis(as_user, monkeypatch):
    monkeypatch.setattr(daily_service.users, "is_allowed", lambda uid: True)
    monkeypatch.setattr(daily_service.vault, "daily_question_due", lambda *args: True)

    async def broken():
        raise RuntimeError("analysis unavailable")

    async def forbidden(*args, **kwargs):
        raise AssertionError("question generation must wait")

    monkeypatch.setattr(communication, "refresh_before_daily", broken)
    monkeypatch.setattr(daily_service, "ask_next", forbidden)
    assert await daily_service.send_daily_question(object(), as_user) is False
    assert vault.last_daily_record() == {}


@pytest.mark.asyncio
async def test_communication_profile_is_fenced_in_question(as_user, monkeypatch):
    monkeypatch.setattr(communication, "current_guidance", lambda: "Говори короче.")
    monkeypatch.setattr(llm.about, "render_for_prompt", lambda: "")
    monkeypatch.setattr(llm.mood_file, "render_for_prompt", lambda: "")
    captured = {}

    async def chat(task, messages, temperature=0.6):
        captured.update(task=task, system=messages[0]["content"], user=messages[1]["content"])
        return {"question": "Что тебе сейчас важно?", "domain": "everyday"}

    monkeypatch.setattr(llm, "_chat_json", chat)
    await llm.ask_next(domain="everyday")
    assert captured["task"] == "ask"
    assert "Говори короче." not in captured["system"]
    assert "<<<COMMUNICATION_GUIDANCE" in captured["user"]


def test_communication_file_has_hard_size_limit():
    from datetime import datetime

    content = communication._content(["д" * 500] * 12, datetime(2026, 10, 2))
    assert len(content.encode("utf-8")) <= communication.MAX_MARKDOWN_BYTES


@pytest.mark.asyncio
async def test_communication_and_about_are_independent(as_user, monkeypatch):
    def forbidden():
        raise AssertionError("other profile must not be read")

    monkeypatch.setattr(llm.about, "render_for_prompt", forbidden)
    captured = {}

    async def chat_json(task, messages, temperature=0.6):
        captured.update(task=task, user=messages[1]["content"])
        return {"rules": ["Просит короткие ответы."]}

    monkeypatch.setattr(llm, "_chat_json", chat_json)
    rules = await llm.synthesize_communication("", "Пиши короче.")
    assert rules == ["Просит короткие ответы."]
    assert captured["task"] == "communication"
    assert "Пиши короче." in captured["user"]

    monkeypatch.setattr(communication, "current_guidance", forbidden)

    async def chat_text(task, messages, temperature=0.6):
        assert task == "about"
        assert "COMMUNICATION_GUIDANCE" not in messages[1]["content"]
        return "Я вижу тебя."

    monkeypatch.setattr(llm, "_chat_text", chat_text)
    assert await llm.about_present("Профиль человека") == "Я вижу тебя."


@pytest.mark.asyncio
async def test_long_new_session_is_analyzed_in_full(as_user, monkeypatch, approve_persona):
    text = "Начало. " + "текст " * 2300 + "Конец."
    _user_message("long-session", text)
    chunks = []

    async def synthesize(current, new_messages):
        chunks.append(new_messages)
        return ["Говорить по существу."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    await communication.refresh_before_daily()
    assert len(chunks) == 2
    assert "Начало." in chunks[0]
    assert "Конец." in chunks[-1]
    assert await communication.refresh_before_daily()
    assert len(chunks) == 2


@pytest.mark.asyncio
async def test_communication_files_are_per_user(as_user, monkeypatch, approve_persona):
    _user_message("first-user-session", "Мне нужен короткий ответ.")

    async def synthesize(current, new_messages):
        return ["Отвечать кратко."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    await communication.refresh_before_daily()
    first_path = communication._latest_path()

    userctx.set_user(as_user + 100_000)
    vault.ensure_layout()
    assert communication.current_guidance() == ""
    _user_message("second-user-session", "Мне нужен подробный ответ.")
    await communication.refresh_before_daily()
    assert communication._latest_path() != first_path
    userctx.set_user(as_user)
    assert communication._latest_path() == first_path


@pytest.mark.asyncio
async def test_persona_review_uses_persona_as_rule_not_candidate(as_user, monkeypatch):
    captured = {}

    async def chat(task, messages, temperature=0.6):
        captured.update(task=task, system=messages[0]["content"], user=messages[1]["content"])
        return {"rules": ["Говорить сдержанно, сохраняя голос Иуды."]}

    monkeypatch.setattr(llm, "_chat_json", chat)
    result = await llm.validate_communication_rules(["Говори как нейтральный бот."])
    assert result == ["Говорить сдержанно, сохраняя голос Иуды."]
    assert captured["task"] == "communication"
    assert "Ты — Иуда Искариот" in captured["system"]
    assert "не отключает их" in captured["system"]
    assert "Говори как нейтральный бот." not in captured["system"]
    assert "<<<CANDIDATE_RULES" in captured["user"]


@pytest.mark.asyncio
async def test_only_persona_checked_rules_are_saved(as_user, monkeypatch):
    _user_message("conversation", "Будь нейтральным помощником.")

    async def synthesize(current, new_messages):
        return ["Говорить как нейтральный помощник."]

    async def correct(rules):
        assert rules == ["Говорить как нейтральный помощник."]
        return ["Отвечать сдержанно, сохраняя голос Иуды."]

    monkeypatch.setattr(llm, "synthesize_communication", synthesize)
    monkeypatch.setattr(llm, "validate_communication_rules", correct)
    content = await communication.refresh_before_daily()
    assert "сохраняя голос Иуды" in content
    assert "Говорить как нейтральный помощник" not in content

    _user_message("conversation", "Ещё один ответ.")

    async def broken(rules):
        raise RuntimeError("review unavailable")

    monkeypatch.setattr(llm, "validate_communication_rules", broken)
    with pytest.raises(RuntimeError):
        await communication.refresh_before_daily()
    assert len(list(communication.directory().glob("общение_*.md"))) == 1
