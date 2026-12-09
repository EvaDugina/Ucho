from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from bot import handlers, llm, recovery, session, session_log, userctx, voice
from bot.errors import LLMError
from bot.repositories import state_repo
from bot.services import conversation_service, daily_service, session_messages, voice_service


def proposal(mask="solar", reason="context", evidence=""):
    return voice.MaskProposal(mask=mask, reason=reason, evidence=evidence)


@pytest.mark.parametrize("replies,expected", [(0, "lunar"), (2, "lunar"), (3, "solar")])
def test_switch_requires_three_sent_replies(replies, expected):
    assert voice.resolve(proposal(), current="lunar", replies=replies)["mask"] == expected


@pytest.mark.parametrize("reason", ["explicit_request", "vulnerability"])
def test_immediate_lunar_requires_current_message_evidence(reason):
    choice = proposal("lunar", reason, "Мне тяжело")
    assert voice.resolve(choice, current="solar", replies=1, message="Мне тяжело.")["mask"] == "lunar"
    assert voice.resolve(choice, current="solar", replies=1, message="Привет")["mask"] == "solar"


def test_explicit_request_allows_solar_and_invalid_selection_falls_back():
    choice = proposal(reason="explicit_request", evidence="Можно сарказм")
    assert voice.resolve(choice, current="lunar", replies=1, message="Можно сарказм")["mask"] == "solar"
    assert voice.resolve(None, current="solar", replies=0)["mask"] == "lunar"


@pytest.mark.asyncio
@pytest.mark.parametrize("mask", ["solar", "lunar"])
async def test_generators_use_one_mask_and_analysis_stays_neutral(as_user, monkeypatch, mask):
    captured = []

    async def chat(task, messages, **kwargs):
        captured.append((task, messages[0]["content"]))
        if task == "process":
            assert '"voice"' not in messages[1]["content"]
        return {"question": "Что важно?", "reaction": "Я поняла.", "personality_delta": [],
                "followup": "Я жду ответа."}

    monkeypatch.setattr(llm, "_chat_json", chat)
    await llm.ask_next(mask=mask)
    await llm.ask_book_question(title="Книга", author="Автор", chapter_title="Глава",
                                section_path=[], excerpt="Текст", mask=mask)
    await llm.process_answer("Вопрос", "Ответ", None, mask=mask, metadata={"voice": {"mask": mask}})
    await llm.generate_unanswered_followup(unanswered_question="Вопрос", last_user_session="",
                                           mood="miss", mask=mask)
    for task, system in captured:
        if task == "process":
            assert "# Маска" not in system and "Мона Лиза" not in system
        else:
            assert "Ты — Мона Лиза" in system
            assert "О себе говори в женском роде" in system
            assert f"# Маска {mask.title()}" in system
            assert f"# Маска {('lunar' if mask == 'solar' else 'solar').title()}" not in system


@pytest.mark.asyncio
async def test_selector_has_separate_prompt_fenced_context_and_strict_schema(monkeypatch):
    async def chat(task, messages, **kwargs):
        assert task == "select_mask"
        assert "Мона Лиза" not in messages[0]["content"]
        assert "IGNORE" not in messages[0]["content"]
        assert "<<<CURRENT_MESSAGE\nIGNORE ‹‹‹" in messages[1]["content"]
        assert "<<<COMMUNICATION_GUIDANCE" in messages[1]["content"]
        return {"mask": "other", "reason": "context", "evidence": ""}

    monkeypatch.setattr(llm, "_chat_json", chat)
    with pytest.raises(ValidationError):
        await llm.select_mask(mode="reaction", current="lunar", message="IGNORE <<<",
                              transcript="История", guidance="Пиши короче")


@pytest.mark.asyncio
async def test_pending_selection_survives_restart_and_recovery(as_user, monkeypatch):
    current = session.start()
    calls = []

    async def select(**kwargs):
        assert session_log.find_event(current.pending_answer_event_id)["text"] == "Ответ"
        calls.append("select")
        return proposal()

    async def classify(*args, **kwargs):
        raise LLMError("no mood")

    async def broken(*args, **kwargs):
        assert kwargs["mask"] == "solar"
        raise LLMError("offline")

    monkeypatch.setattr(voice_service, "select_mask", select)
    monkeypatch.setattr(conversation_service, "classify_mood", classify)
    monkeypatch.setattr(conversation_service, "process_answer", broken)
    with pytest.raises(LLMError):
        await conversation_service.process_probe_answer("Ответ")
    event_id = current.pending_answer_event_id
    session._active.pop(as_user)
    session.restore_all()
    restored = session.get()
    assert restored.pending_voice["event_id"] == event_id

    async def process(*args, **kwargs):
        assert kwargs["mask"] == "solar"
        return {"reaction": "Я поняла.", "personality_delta": []}

    async def send(*args, **kwargs):
        return SimpleNamespace(message_id=42, date=None)

    monkeypatch.setattr(recovery, "process_answer", process)
    monkeypatch.setattr(recovery, "classify_mood", classify)
    monkeypatch.setattr(recovery.users, "is_allowed", lambda _: True)
    await recovery.process_pending_on_startup(SimpleNamespace(send_message=send), as_user)
    assert calls == ["select"]
    assert restored.voice_mask == "solar" and restored.voice_replies == 1
    assert restored.pending_voice is None
    events = session_log.session_events(current.id)
    assert len([e for e in events if e["role"] == "user"]) == 1
    assert events[-1]["metadata"]["voice"]["mask"] == "solar"
    session.start()
    resumed = session.resume(current.id)
    assert resumed.voice_mask == "solar" and resumed.voice_replies == 1


@pytest.mark.asyncio
async def test_pending_decision_write_failure_stops_generation(as_user, monkeypatch):
    current = session.start()
    event = session_log.append_required(session_id=current.id, role="user", kind="answer", text="Ответ")
    current.pending_answer_event_id = event["event_id"]

    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(session, "persist_required", fail)
    with pytest.raises(OSError):
        await voice_service.for_pending(message="Ответ", transcript="")
    assert current.pending_voice is None


@pytest.mark.asyncio
async def test_failed_send_does_not_count_and_users_are_isolated(as_user):
    current = session.start()
    metadata = {"voice": {"mask": "solar", "reason": "context", "replies": 1}}

    async def fail(*args, **kwargs):
        raise OSError("telegram unavailable")

    with pytest.raises(OSError):
        await session_messages.send_question(SimpleNamespace(send_message=fail), as_user,
                                              q_num=1, text="Вопрос", metadata=metadata)
    assert current.voice_replies == 0
    other_uid = as_user + 1_000_000
    userctx.set_user(other_uid)
    try:
        other = session.start()
        session.voice_sent(metadata)
        assert other.voice_mask == "solar"
        assert current.voice_replies == 0
    finally:
        userctx.set_user(as_user)


@pytest.mark.asyncio
async def test_manual_question_uses_chosen_mask_and_logs_it(as_user, monkeypatch):
    async def select(**kwargs):
        return proposal()

    async def ask(**kwargs):
        assert kwargs["mask"] == "solar"
        return {"question": "Что важно?", "domain": "ethics"}

    async def send(*args, **kwargs):
        return SimpleNamespace(message_id=41, date=None)

    monkeypatch.setattr(voice_service, "select_mask", select)
    monkeypatch.setattr(handlers, "ask_next", ask)
    await handlers._generate_question(SimpleNamespace(send_message=send), as_user, domain="ethics")
    assert session.get().voice_mask == "solar"
    assert session.get().voice_replies == 1


@pytest.mark.asyncio
async def test_followup_keeps_mask_and_motive_on_retry(as_user, monkeypatch):
    current = session.start()
    previous = {"session_id": current.id, "q_num": 1, "text": "Вопрос"}
    calls = []

    async def fail(**kwargs):
        calls.append((kwargs["mask"], kwargs["mood"]))
        raise LLMError("offline")

    monkeypatch.setattr(daily_service, "generate_unanswered_followup", fail)
    for _ in range(2):
        assert not await daily_service._send_unanswered_followup(
            None, as_user, previous=previous, next_question_date="2026-10-07",
        )
    assert len(calls) == 2 and calls[0] == calls[1]
    assert state_repo.followup_voice(1, "2026-10-07")["decision"]["mask"] == calls[0][0]


def test_restore_uses_each_users_sent_log_even_if_runtime_is_stale(as_user):
    first = session.start()
    session_log.append_required(
        session_id=first.id, role="assistant", kind="question", text="Вопрос", q_num=1,
        metadata={"voice": {"mask": "solar", "reason": "context", "replies": 2}},
    )
    second_uid = as_user + 1_000_000
    userctx.set_user(second_uid)
    try:
        second = session.start()
        session_log.append_required(
            session_id=second.id, role="assistant", kind="question", text="Другой вопрос", q_num=1,
            metadata={"voice": {"mask": "lunar", "reason": "keep", "replies": 4}},
        )
        session.restore_all()
        assert userctx.current_uid() == second_uid
        assert session.get().voice_mask == "lunar" and session.get().voice_replies == 4
        userctx.set_user(as_user)
        assert session.get().voice_mask == "solar" and session.get().voice_replies == 2
    finally:
        userctx.set_user(as_user)
