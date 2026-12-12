"""Веб-стенд проходит реальный диспетчер. Сеть модели заменена на границе SDK."""
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from openai import AsyncOpenAI

from bot import config, llm, session_log, userctx
from bot.devweb import __main__ as entrypoint
from bot.devweb import generation
from bot.devweb.chat import Chat
from bot.devweb.generation import preview
from bot.devweb.server import Studio, create_app
from bot.devweb.settings import DEFAULT_MODEL, MODELS, Drafts
from bot.services import voice_service


class Fragments:
    def __init__(self, chunks, gate=None):
        self.chunks, self.gate = chunks, gate

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def __aiter__(self):
        for index, value in enumerate(self.chunks):
            if index == 1 and self.gate:
                await self.gate.wait()
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=value))])


def reply(data):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)))])


async def settle(chat):
    await asyncio.wait_for(asyncio.gather(*chat.tasks), 5)


def test_debug_off_disables_web_and_login(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "DEBUG", False)
    monkeypatch.setenv("UCHO_DEV_WEB", "1")
    key = tmp_path / "key"
    monkeypatch.setattr(entrypoint, "KEY_FILE", key)
    check_vault = Mock()
    monkeypatch.setattr(entrypoint, "_check_vault", check_vault)
    monkeypatch.setattr(sys, "argv", ["bot.devweb"])
    entrypoint.main()
    check_vault.assert_not_called()
    assert not key.exists()
    key.write_text("old-link")
    monkeypatch.setattr(sys, "argv", ["bot.devweb", "login"])
    with pytest.raises(SystemExit, match="Веб-чат выключен"):
        entrypoint.main()
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_retry_clears_preview_and_style_warnings_do_not_block(as_user, tmp_path, monkeypatch):
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    chat = Chat(as_user)
    create = AsyncMock(side_effect=[
        Fragments(['{"question":"Черновик","domain":"wrong"}']),
        Fragments(['{"question":"Два? Ещё вопрос?","domain":"work"}']),
    ])
    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    turn = chat.submit(studio.dispatcher, studio.drafts, "/ask тема", DEFAULT_MODEL, "lunar")
    await settle(chat)
    assert [step["status"] for step in turn["steps"][-2:]] == ["повтор", "готово"]
    assert turn["status"] == "готово" and not turn["preview"] and turn["checks"]["issues"]
    assert "Два? Ещё вопрос?" in turn["messages"][0]["text"]
    assert "Черновик" not in str(turn)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("provider", ["OpenRouter", "AITunnel"])
async def test_web_ask_menu_mask_snapshot_and_live_stream(as_user, tmp_path, monkeypatch, model, provider):
    monkeypatch.setattr(generation, "LLM_PROVIDER_NAME", provider)
    wire_model = model if provider == "OpenRouter" else model.split("/")[1]
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    chat = Chat(as_user)
    drafts = studio.drafts
    gate = asyncio.Event()
    calls = AsyncMock(return_value=Fragments(['{"question":"Что', ' важно?","domain":"work"}'], gate))
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    item = chat.submit(studio.dispatcher, drafts, "/ask", model, "observer")
    await settle(chat)
    menu = item["messages"][0]["id"]
    answer = chat.submit(studio.dispatcher, drafts, "Труд", DEFAULT_MODEL, None, (menu, "ask:work"))
    async with asyncio.timeout(4):
        while not answer["preview"]:
            await asyncio.sleep(.01)
    assert answer["preview"] == "Что" and not answer["messages"]
    assert chat.info()["voiceName"] is None
    drafts.save({"path": "dialogue/ask.md", "text": "Будущий промпт", "temperature": .37})
    gate.set()
    await settle(chat)
    assert calls.await_count == 1
    args = calls.await_args.kwargs
    assert args["stream"] and args["model"] == wire_model and args["temperature"] == .8
    assert "Будущий промпт" not in args["messages"][0]["content"]
    assert answer["voice"] == "observer" and "Что важно?" in answer["messages"][0]["text"]
    assert chat.info()["voiceName"] == "Observer"
    assert answer["steps"][0]["label"] == "Выбрано вручную"
    assert "buttons" not in item["messages"][0]
    later = chat.submit(studio.dispatcher, drafts, "/ask работа", model, "lunar")
    await settle(chat)
    assert later["steps"][-1]["temperature"] == .37
    assert "Будущий промпт" in later["steps"][-1]["system"]
    assert later["steps"][-1]["model"] == wire_model
    assert later["steps"][-1]["provider"] == provider
    assert chat.info()["voiceName"] == "Lunar"


@pytest.mark.asyncio
async def test_history_keeps_last_successful_voice_until_clear(as_user):
    chat = Chat(as_user)
    try:
        assert chat.info()["voiceName"] is None
        chat.turns.extend([
            {"status": "готово", "voiceName": "Моя маска"},
            {"status": "готово", "input": "/help"},
            {"status": "ошибка", "voiceName": "Observer"},
            {"status": "прервано", "voiceName": "Lunar"},
        ])
        assert chat.info()["voiceName"] == "Моя маска"
        chat.clear({"status": "выполняется", "input": "/leta"})
        assert chat.info()["voiceName"] is None
    finally:
        await chat.bot.session.close()


@pytest.mark.asyncio
async def test_all_note_steps_use_selected_model_and_cancel_keeps_raw(as_user, tmp_path, monkeypatch):
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    chat = Chat(as_user)
    model = list(MODELS)[-1]
    monkeypatch.setattr(voice_service, "select_mask", llm.select_mask)
    gate = asyncio.Event()
    calls = AsyncMock(side_effect=[
        reply({"sign": "+", "energy": "normal", "direction": "auto", "quality": "спокойствие", "dominance": "normal"}),
        reply({"mask": "solar", "reason": "context", "evidence": ""}),
        reply({"personality_delta": []}),
        Fragments(['{"reaction":"Принято. Что случилось? Дальше', ' тише."}'], gate),
    ])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    first = chat.submit(studio.dispatcher, studio.drafts, "Пробная запись", model, None)
    async with asyncio.timeout(4):
        while not first["preview"]:
            await asyncio.sleep(.01)
    assert first["preview"] == "Принято. Что случилось?"
    assert all(call.kwargs["model"] == "deepseek-v4.1-flash" for call in calls.await_args_list)
    assert all(step["provider"] == "AITunnel" for step in first["steps"])
    assert len(first["steps"]) == 4
    second = chat.submit(studio.dispatcher, studio.drafts, "/pebble", model, None)
    await settle(chat)
    assert first["status"] == "прервано" and first["messages"] == []
    assert second["messages"][0]["text"] == "Больно."
    assert [e["text"] for e in session_log.iter_events()] == ["Пробная запись"]


def test_drafts_survive_restart_and_diff_contains_only_changed_prompt(tmp_path):
    path = tmp_path / "draft.json"
    drafts = Drafts(path)
    before = drafts.revision
    initial_diff = drafts.diff()
    drafts.save({"path": "dialogue/ask.md", "text": "Новый вопрос", "temperature": .3})
    restored = Drafts(path)
    assert restored.revision == drafts.revision != before
    assert restored.data["temperatures"] == {"ask": .3}
    assert "+++ b/prompts/dialogue/ask.md" in restored.diff()
    restored.save({"path": "dialogue/ask.md", "text": restored.base["dialogue/ask.md"], "temperature": .8})
    assert restored.diff() == initial_diff and not restored.data["temperatures"]
    with pytest.raises(ValueError):
        restored.save({"path": "../bad", "text": "Нет"})


@pytest.mark.asyncio
async def test_web_http_access_commands_sse_and_settings(tmp_path):
    async with TestClient(TestServer(create_app("testing", tmp_path / "drafts.json"))) as client:
        assert "<title>Яблонная — чат с Лизой</title>" in await (await client.get("/")).text()
        assert (await client.get("/api/catalog")).status == 401
        assert (await client.post("/api/login", json={"key": "testing"}, headers={"Origin": "http://elsewhere"})).status == 403
        assert (await client.post("/api/login", json={"key": "testing"})).status == 200
        assert len((await (await client.get("/api/catalog")).json())["commands"]) == 8
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        assert (await (await client.put(url + "/model", json={"model": list(MODELS)[1]})).json())["model"] == list(MODELS)[1]
        assert (await client.post(url + "/messages", json={"menu": 555, "value": "ask:any"})).status == 409
        assert (await client.post(url + "/messages", json={"model": "other", "text": "/start"})).status == 400
        response = await client.get(url + "/events")
        assert await response.content.readline() == b"event: snapshot\n"
        assert (await client.post(url + "/messages", json={"text": "/start"})).status == 202
        async with asyncio.timeout(4):
            while b"/start-mirror.png" not in await response.content.readline():
                pass
        response.close()
        assert (await client.put("/api/settings", json={"revision": "outdated"})).status == 409


@pytest.mark.asyncio
async def test_mirror_trace_hidden_while_public_answer_is_unchanged_and_leta_is_isolated(as_user, tmp_path, monkeypatch):
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    first, other = Chat(as_user), Chat(as_user + 100_000)
    secret = "У синей реки светились фонари"
    for chat in (first, other):
        userctx.set_user(chat.uid)
        session_log.append_required(session_id="initial", role="user", kind="note", text=secret)
    from bot import about, communication, diary
    from bot.services import about_service

    monkeypatch.setattr(communication, "refresh_for_report", AsyncMock())
    monkeypatch.setattr(about_service, "refresh_profile", AsyncMock(return_value=("", "", "")))
    monkeypatch.setattr(about, "render_for_prompt", lambda: "")
    monkeypatch.setattr(diary, "index", AsyncMock(return_value=([], True)))
    calls = AsyncMock(return_value=reply({"text": secret}))
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    turn = first.submit(studio.dispatcher, studio.drafts, "/mirror", DEFAULT_MODEL, None)
    await settle(first)
    assert secret not in json.dumps(turn["steps"], ensure_ascii=False)
    assert turn["messages"][0]["text"] == secret
    calls.assert_awaited_once()
    first.submit(studio.dispatcher, studio.drafts, "/leta УДАЛИТЬ " + str(first.uid), DEFAULT_MODEL, None)
    await settle(first)
    userctx.set_user(first.uid)
    assert not list(session_log.iter_events()) and len(first.turns) == 1
    userctx.set_user(other.uid)
    assert list(session_log.iter_events())[0]["text"] == secret


def test_partial_json_shows_questions_without_service_fields():
    assert preview("ask", '{"domain":"work","question":"До') == "До"
    assert preview("ask", '{"domain":"work"') == ""
    assert preview("reaction", '{"reaction":"Да. Правда?! Скорее') == "Да. Правда?!"


@pytest.mark.asyncio
async def test_openai_sdk_stream_publishes_before_second_network_chunk(as_user, tmp_path, monkeypatch):
    release = asyncio.Event()

    class WireStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in ['{"question":"Какая', ' деталь?","domain":"work"}']:
                data = {"choices": [{"index": 0, "delta": {"content": part}}]}
                yield ("data: " + json.dumps(data) + "\n\n").encode()
                await release.wait()
            yield b"data: [DONE]\n\n"

    def endpoint(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "gemini-3.8-flash" and body["stream"]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=WireStream())

    async with AsyncOpenAI(api_key="test", base_url="http://model.test/v1",
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(endpoint))) as client:
        monkeypatch.setattr(llm, "_client", client)
        studio = Studio("test", Drafts(tmp_path / "draft.json"))
        chat = Chat(as_user)
        turn = chat.submit(studio.dispatcher, studio.drafts, "/ask work", DEFAULT_MODEL, "observer")
        try:
            async with asyncio.timeout(4):
                while turn["preview"] != "Какая":
                    await asyncio.sleep(.01)
            assert not turn["messages"]
        finally:
            release.set()
            await settle(chat)
        assert "Какая деталь?" in turn["messages"][0]["text"]

@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [0, 1, 2, 3])
async def test_retry_offline_keeps_original_raw_and_avoids_cascade(as_user, tmp_path, monkeypatch, fail_at):
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    chat = Chat(as_user)
    monkeypatch.setattr(voice_service, "select_mask", llm.select_mask)
    responses = [
        reply({"sign": "+", "energy": "normal", "direction": "auto", "quality": "спокойствие", "dominance": "normal"}),
        reply({"mask": "solar", "reason": "context", "evidence": ""}),
        reply({"personality_delta": []}),
        Fragments(['{"reaction":"Я запомнила."}']),
    ]
    retry_from = fail_at if fail_at < 3 else 2
    calls = AsyncMock(side_effect=[
        *responses[:fail_at], httpx.ConnectTimeout("не показывать"), *responses[retry_from:]])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    turn = chat.submit(studio.dispatcher, studio.drafts, "Снова пробую", DEFAULT_MODEL, None)
    await settle(chat)
    assert calls.await_count == fail_at + 1
    assert turn["status"] == "ошибка" and turn["retryable"]
    assert turn["steps"][-1]["error"] == "timeout" and "не показывать" not in str(turn)
    raw = list(session_log.iter_events())
    assert len(raw) == 1
    assert chat.retry(studio.dispatcher, turn["id"])
    assert not chat.retry(studio.dispatcher, turn["id"])
    await settle(chat)
    assert len(chat.turns) == 1
    assert turn["status"] == "готово" and turn["messages"][-1]["text"] == "Я запомнила."
    assert not chat.retry(studio.dispatcher, turn["id"])
    events = list(session_log.iter_events())
    assert len(events) == 2 and events[0] == raw[0]
    await chat.bot.session.close()
    studio.drafts.db.close()
