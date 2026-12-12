"""Голос и сравнения без Telegram и внешних обращений."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from bot import llm, model_context, session_log, userctx, voice
from bot.devweb.server import create_app
from bot.devweb.settings import DEFAULT_MODEL, MODELS, Drafts
from bot.voice_config import Edition, baseline, load_project


def test_migration_versions_and_publication(tmp_path):
    old = tmp_path / "settings.json"
    old.write_text(json.dumps({"prompts": {"dialogue/ask.md": "test"}, "temperatures": {"ask": .4}}))
    drafts = Drafts(old)
    first = drafts.revision
    assert drafts.edition.prompts["dialogue/ask.md"] == "test\n"
    preview = drafts.preview()
    data = drafts.data
    data["traits"]["warmth"] = 5
    data["speech"]["ban"] = ["выражение"]
    data["examples"].append({"id": "a", "mask": "lunar", "task": "reaction", "input": "Сон", "answer": "Сны."})
    drafts.commit(data)
    assert drafts.snapshot(first).edition.traits["warmth"] == 3
    with pytest.raises(ValueError):
        drafts.publish(preview["token"])
    drafts.publish(drafts.preview()["token"])
    assert load_project(drafts.publication).model_dump() == drafts.data
    assert "Сны." in drafts.edition.sections("reaction", "lunar")["Примеры"]
    assert "Примеры" not in drafts.edition.sections("ask", "lunar")
    assert "Характер" not in baseline().sections("ask", "solar")
    assert Drafts(old).data == data and old.exists()


def test_retired_steps_ignored_in_drafts_snapshots_and_publication(tmp_path):
    old = tmp_path / "settings.json"
    removed = {"prompts": {"analysis/communication-review.md": "old", "dialogue/telo.md": "Старый образ"},
               "temperatures": {"communication-review": .4, "telo": .6}}
    old.write_text(json.dumps({
        "prompts": {**removed["prompts"], "diary/miniature.md": "Моя миниатюра"},
        "temperatures": {**removed["temperatures"], "miniature": .73},
    }))
    drafts = Drafts(old)
    assert drafts.edition.prompts["diary/miniature.md"] == "Моя миниатюра\n"
    assert drafts.edition.temperatures == {"miniature": .73}
    assert removed["prompts"].keys().isdisjoint(drafts.edition.prompts)
    data = drafts.data
    for field, values in removed.items():
        data[field].update(values)
    raw = json.dumps(data)
    publication = tmp_path / "voice.json"
    publication.write_text(raw)
    assert load_project(publication) == drafts.edition
    with drafts.db:
        version = drafts.db.execute("INSERT INTO versions(data) VALUES(?)", (raw,)).lastrowid
    assert drafts.snapshot(version).edition == drafts.edition


def test_manual_and_auto_mask_policy():
    data = baseline().model_dump()
    data["masks"]["new"] = dict(name="Новая", text="Шепчи.", rules="Тишина")
    active = SimpleNamespace(edition=Edition.model_validate(data))
    token = model_context.experiment.set(active)
    try:
        assert "Шепчи." in llm._system("ask", "new")
        assert "Шепчи." not in llm._system("process")
        with pytest.raises(ValidationError):
            voice.MaskProposal(mask="new", reason="context", evidence="")
        active.edition.masks["new"].auto = True
        assert "Тишина" in active.edition.selector()
        assert voice.MaskProposal(mask="new", reason="context", evidence="").mask == "new"
        data["masks"]["lunar"]["active"] = False
        with pytest.raises(ValidationError):
            Edition.model_validate(data)
    finally:
        model_context.experiment.reset(token)


class Stream:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def __aiter__(self):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content='{"question":"Что важно?", "domain":"work", "reaction":"Мне понятно."}'))])


async def result(client, job):
    async with asyncio.timeout(5), client.get("/api/jobs/" + job["id"] + "/events", read_bufsize=2**20) as response:
        assert response.status == 200
        async for line in response.content:
            if line.startswith(b"data: "):
                last = json.loads(line[6:])
    return last


@pytest.mark.asyncio
async def test_feedback_keeps_long_answer_and_limits_only_prompt(tmp_path):
    path = tmp_path / "draft.json"
    payload = {"task": "reaction", "mask": "lunar", "input": "Пример", "answer": "Слово " * 2000 + "Конец."}
    async with TestClient(TestServer(create_app("test", path))) as client:
        await client.post("/api/login", json={"key": "test"})
        result = await client.post("/api/library/feedback", json=payload)
        assert result.status == 200
        saved, = await (await client.get("/api/library/feedback")).json()
        assert saved["answer"] == payload["answer"]
    data = baseline().model_dump()
    data["examples"] = [{"id": "example", **payload}]
    edition = Edition.model_validate(data)
    example = edition.sections("reaction", "lunar")["Примеры"]
    assert "Слово" in example and "Конец." not in example
    assert edition.examples[0].answer == payload["answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["reaction", "ask"])
async def test_arena_raw_once_votes_fork_and_report(tmp_path, monkeypatch, task):
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        if kwargs.get("stream"):
            return Stream()
        content = json.dumps({"personality_delta": [], "sign": "+", "energy": "normal", "direction": "auto",
                              "quality": "спокойствие", "dominance": "normal"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    variants = [{"mask": "lunar", "model": model} for model in MODELS]
    async with TestClient(TestServer(create_app("test", tmp_path / "draft.json"))) as client:
        assert (await client.get("/api/publication")).status == 401
        await client.post("/api/login", json={"key": "test"})
        payload = {"input": "Сегодня", "task": task, "variants": variants}
        job = await result(client, await (await client.post("/api/jobs", json=payload)).json())
        assert job["status"] == "готово", job
        assert all(t["status"] == "готово" for t in job["variants"]), job
        assert len(calls) == (5 if task == "reaction" else 3)
        assert calls[-1]["messages"][1:] == calls[-3]["messages"][1:]
        url = "/api/jobs/" + job["id"]
        await (await client.post(url, json={"action": "retry", "index": 1})).read()
        await result(client, job)
        assert len(calls) == (6 if task == "reaction" else 4)
        assert (await (await client.post(url, json={"action": "vote", "winner": 1})).json())["vote"] == 1
        assert (await client.post(url, json={"action": "vote", "winner": 0})).status == 400
        chat = await (await client.post(url, json={"action": "fork"})).json()
        assert chat["voiceName"] == "Lunar"
        catalog = await (await client.get("/api/catalog")).json()
        assert catalog["chats"][0] == chat
        userctx.set_user(int(chat["id"]))
        events = session_log.iter_events()
        assert len(events) == (2 if task == "reaction" else 1)
        assert events[-1]["role"] == "assistant"
        assert len(await (await client.get("/api/library/case")).json()) == 30
        report = await result(client, await (await client.post("/api/jobs", json={
            "cases": ["base-0-0", "base-9-0"], "variants": [{"mask": "solar", "model": DEFAULT_MODEL}]})).json())
        assert report["status"] == "готово" and len(report["rows"]) == 2
        assert (await (await client.get("/api/library/report")).json())[0]["passed"] == 2
        assert len(session_log.iter_events()) == len(events)


@pytest.mark.asyncio
async def test_published_telegram_speech_and_separate_temperatures(tmp_path, as_user, monkeypatch, stub_completion):
    from bot.devweb.diagnostics import check

    drafts = Drafts(tmp_path / "old.json")
    data = drafts.data
    data["temperatures"] = {"ask": .25, "process": .33, "diary-entry": .44}
    data["masks"]["spring"] = {"name": "Апрель", "text": "Словно в саду.", "temperature": .77,
                              "speech": {"ban": ["выражение"], "dots": "никогда"}}
    data["traits"]["direct"] = 5
    drafts.commit(data)
    drafts.publish(drafts.preview()["token"])
    project = load_project(drafts.publication)
    monkeypatch.setattr(model_context, "published", lambda: project)
    calls = []

    async def fake(route, messages, temperature):
        calls.append((route, messages[0]["content"], temperature))
        if route.startswith("diary-"):
            return {"facts": [], "observations": []}
        return {"question": "Что там?", "domain": "work"}

    stub_completion(fake)
    await llm.ask_next(mask="spring")
    assert calls[-1][2] == .77 and "Словно в саду" in calls[-1][1]
    assert "Сразу и лаконично" in calls[-1][1]
    await llm.ask_next(mask="lunar")
    assert calls[-1][2] == .25 and "Словно в саду" not in calls[-1][1]
    await llm.diary_json("diary-entry", {})
    assert calls[-1][2] == .44
    await llm.diary_json("diary-week", {})
    assert calls[-1][0] == "diary-week" and "Словно в саду" not in calls[-1][1]
    assert len(check("Выражение…", "reaction", project.masks["spring"].speech)["issues"]) == 2


@pytest.mark.asyncio
async def test_settings_history_preview_and_stale_publish(tmp_path):
    path = tmp_path / "draft.json"
    async with TestClient(TestServer(create_app("test", path))) as client:
        await client.post("/api/login", json={"key": "test"})
        before = await (await client.get("/api/publication")).json()
        initial = await (await client.get("/api/settings")).json()
        fields = {"revision": initial["revision"], "path": "dialogue/ask.md", "temperature": .35, "text": "Один вопрос"}
        assert (await client.put("/api/settings", json=fields)).status == 200
        assert (await client.put("/api/settings", json=fields)).status == 409
        history = await (await client.get("/api/prompt-history?path=dialogue/ask.md")).json()
        assert len(history) == 2 and history[0]["temperature"] == .35
        assert (await client.post("/api/publication", json={"token": before["token"]})).status == 400
        current = await (await client.get("/api/publication")).json()
        assert (await client.post("/api/publication", json={"token": current["token"]})).status == 200
        restored = load_project(tmp_path / "published" / "voice.json")
        assert restored.prompts["dialogue/ask.md"] == "Один вопрос\n"
        assert not (await (await client.get("/api/settings")).json())["pending"]


@pytest.mark.asyncio
async def test_existing_chat_replay_uses_original_snapshot_and_leta_forgets_it(tmp_path, monkeypatch):
    from bot.devweb.chat import Chat
    from bot.devweb.lab import Job
    from bot.devweb.server import Studio

    calls = []

    async def create(**options):
        calls.append(options)
        return Stream()

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    studio = Studio("test", Drafts(tmp_path / "test.json"))
    chat = Chat(1233586)
    chat.on_clear = studio.forget
    studio.chats[str(chat.uid)] = chat
    turn = chat.submit(studio.dispatcher, studio.drafts, "/ask Сегодня", DEFAULT_MODEL, "solar")
    await asyncio.gather(*chat.tasks)
    previous = session_log.iter_events()
    studio.drafts.save({"path": "dialogue/ask.md", "temperature": .4, "text": "Завтра"})
    job = Job(studio, {"source": {"chat": str(chat.uid), "turn": turn["id"]},
                       "variants": [{"model": DEFAULT_MODEL, "mask": "lunar", "revision": 1}]})
    studio.jobs[job.id] = job
    await job.task
    assert len(calls) == 2 and calls[0]["messages"][1:] == calls[1]["messages"][1:]
    assert "Завтра" not in calls[1]["messages"][0]["content"]
    assert session_log.iter_events() == previous
    chat.clear(turn)
    assert not studio.jobs and not chat.replays
    await chat.bot.session.close()
    studio.drafts.db.close()
