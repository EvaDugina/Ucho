"""Переключатели версии, вызовы модели и замороженный контекст сравнения."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from bot import llm, model_context, mood_file, moods, recovery, session, session_log, vault
from bot.devweb.lab import replay_input
from bot.devweb.settings import Drafts
from bot.services import about_service, conversation_service, voice_service
from bot.voice_config import Edition, Example, baseline, load_project

MOOD = {"sign": "-", "energy": "low", "direction": "auto",
        "quality": "грусть_тоска", "dominance": "low"}


def test_switches_survive_versions_and_publication(tmp_path):
    drafts = Drafts(tmp_path / "draft.json")
    old = drafts.data
    del old["mood_enabled"], old["speech_enabled"]
    previous = Edition.model_validate(old)
    assert previous.mood_enabled and previous.speech_enabled
    for field in ("mood_enabled", "speech_enabled"):
        with pytest.raises(ValidationError):
            Edition.model_validate({**old, field: "false"})
    data = {**old, "mood_enabled": False, "speech_enabled": False}
    drafts.save({"edition": data})
    drafts.publish(drafts.preview()["token"])
    saved = load_project(drafts.publication)
    assert saved == drafts.snapshot(drafts.revision).edition
    assert saved.model_dump() == data
    assert not drafts.view()["pending"]
    data["masks"]["lunar"]["speech"]["minimum"] = -1
    with pytest.raises(ValidationError):
        Edition.model_validate(data)


def test_local_options_never_change_publication_or_ask(tmp_path):
    path = tmp_path / "draft.json"
    drafts = Drafts(path)
    old = drafts.revision
    drafts.publish(drafts.preview()["token"])
    published = drafts.publication.read_bytes()
    ask = drafts.edition.sections("ask", "solar")
    with pytest.raises(ValidationError):
        drafts.commit({**drafts.data, "reaction_options": {"mood": "false"}})
    drafts.commit({**drafts.data, "reaction_options": {"process": False, "speech": False}})
    assert drafts.edition.sections("ask", "solar") == ask
    assert not drafts.view()["pending"] and not drafts.preview()["diff"]
    assert "reaction_options" not in drafts.preview()["edition"]
    drafts.publish(drafts.preview()["token"])
    assert drafts.publication.read_bytes() == published
    assert b"reaction_options" not in published
    drafts.db.close()
    drafts = Drafts(path)
    assert not drafts.edition.reaction.process
    assert drafts.snapshot(old).edition.reaction.process
    drafts.commit({**drafts.data, "reaction_options": {"mood": True, "speech": True},
                   "mood_enabled": False, "speech_enabled": False})
    assert not drafts.edition.reaction.mood and not drafts.edition.reaction.speech
    drafts.db.close()


@pytest.mark.parametrize("task", ["reaction", "ask"])
def test_speech_only_removes_additional_rules(task):
    version = baseline()
    version.speech = {"ban": ["вот это да"]}
    version.masks["lunar"].speech = {"dots": "никогда"}
    version.traits["warmth"] = 4
    version.examples = [Example(id="1", mask="lunar", task=task, input="Утро", answer="Светает.")]
    original = version.sections(task, "lunar")
    assert "вот это да" in original["Речь"] and "никогда" in original["Речь"]
    version.speech_enabled = False
    assert version.mood_enabled
    assert version.speech_rules(task, "lunar") == {}
    assert version.sections(task, "lunar") == {k: v for k, v in original.items() if k != "Речь"}
    version.speech_enabled = True
    assert version.sections(task, "lunar") == original


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_mood_off_skips_every_source(as_user, monkeypatch, stub_completion, restart):
    version = baseline()
    version.mood_enabled = False
    version.speech = {"ban": ["тестовое выражение"]}
    monkeypatch.setattr(model_context, "published", lambda: version)
    monkeypatch.setattr(voice_service, "select_mask", llm.select_mask)
    current = session.start(domain="everyday")
    session.set_question("Что случилось?", "everyday", q_num=1)
    mood_file.set_current(moods.session_mood([MOOD]))
    previous = mood_file.path().read_bytes()
    classify = AsyncMock(return_value=MOOD)
    for module in [conversation_service, recovery, llm]:
        monkeypatch.setattr(module, "classify_mood", classify)
    seen = {}

    async def complete(task, messages, temperature):
        seen[task] = messages
        return {"select_mask": {"mask": "lunar", "reason": "insufficient_context", "evidence": ""},
                "process": {"personality_delta": []}, "reaction": {"reaction": "Я слышу тебя."},
                "ask": {"question": "Что было дальше?", "domain": "work"}}[task]

    stub_completion(complete)
    if restart:
        event = session_log.append_required(session_id=current.id, role="user", kind="answer",
                                            text="Я здесь", q_num=1, domain="everyday")
        current.pending_answer = event["text"]
        current.pending_answer_event_id = event["event_id"]
        session.persist()
        monkeypatch.setattr(recovery.users, "is_allowed", lambda _: True)
        send = AsyncMock(return_value=SimpleNamespace(message_id=77, date=None))
        await recovery.process_pending_on_startup(SimpleNamespace(send_message=send), as_user)
    else:
        await conversation_service.process_probe_answer("Я здесь")
    await llm.ask_next(hint="Работа")
    await about_service.refresh_profile()
    classify.assert_not_awaited()
    assert list(seen) == ["select_mask", "process", "reaction", "ask"]
    for task, (system, user) in seen.items():
        assert "current_mood" not in user["content"] and "CURRENT_MOOD" not in user["content"]
        assert "current_message_mood" not in user["content"] and "грусть_тоска" not in user["content"]
        assert "analyzed_at" not in user["content"]
        if task in {"reaction", "ask"}:
            assert "тестовое выражение" in system["content"]
    assert "personality_delta" in seen["reaction"][1]["content"]
    assert mood_file.path().read_bytes() == previous and current.mood_trajectory == []
    assert not list((vault.mood_dir() / "events").glob("*.jsonl"))


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["reaction", "ask"])
async def test_replay_respects_target_version_without_rewriting_original(as_user, monkeypatch, stub_completion, task):
    version = baseline()
    monkeypatch.setattr(model_context, "published", lambda: version)
    mood_file.set_current(moods.session_mood([MOOD]))
    monkeypatch.setattr(llm.about, "render_for_prompt", lambda: "Сохранённый профиль")
    snapshot = {}

    async def complete(route, messages, temperature):
        snapshot["messages"] = messages[1:]
        return {"process": {"personality_delta": []}, "reaction": {"reaction": "Ответ."},
                "ask": {"question": "Когда?", "domain": "work"}}[route]

    stub_completion(complete)
    if task == "reaction":
        await llm.process_answer("Вопрос", "Работа", "work", mood=MOOD)
    else:
        await llm.ask_next(hint="Работа")
    original = replay_input(snapshot, version)[0]["content"]
    assert "analyzed_at" in original
    version.mood_enabled = False
    cleaned = replay_input(snapshot, version)[0]["content"]
    assert "analyzed_at" not in cleaned and "current_mood" not in cleaned and "CURRENT_MOOD" not in cleaned
    assert "Сохранённый профиль" in cleaned and "Работа" in cleaned
    assert snapshot["messages"][0]["content"] == original
