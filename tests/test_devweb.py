"""Веб-стенд проходит реальный диспетчер. Сеть модели заменена на границе SDK."""
import asyncio
import json
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from openai import AsyncOpenAI

from bot import config, llm, request_runtime, session, session_log, userctx
from bot.devweb import __main__ as entrypoint
from bot.devweb import books, generation, history, provider, server
from bot.devweb.chat import RETENTION_MS, Chat
from bot.devweb.generation import preview
from bot.devweb.lab import Job, fork
from bot.devweb.server import Studio, create_app
from bot.devweb.settings import DEFAULT_MODEL, MODELS, Drafts
from bot.services import session_messages, voice_service
from bot.voice_config import ReactionOptions


def test_dialogue_stream_preserves_direct_speech_and_line_breaks():
    assert preview("lisa_dialogue", '{"text":"Я решила') == "Я решила"
    text = "Я передумала. Дважды.\nА теперь скучаю. Расскажешь?"
    assert preview("lisa_dialogue", json.dumps({"text": text})) == text
    assert preview("lisa_entry", json.dumps({"text": text})) == ""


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
    loop = asyncio.get_running_loop()
    start = loop.time()
    details = []

    def observe():
        # Стек после отмены заканчивается на shield. До отмены виден сам шаг.
        request = request_runtime._active.get((chat.bot.id, chat.uid))
        coro = request.task.get_coro() if request and request.task else None
        chain = []
        while hasattr(coro, "cr_code"):
            chain.append(coro.cr_code.co_name)
            coro = coro.cr_await
        details.append(f"lag={loop.time() - start - 4.95:.3f}s, stack={chain}")

    alarm = loop.call_later(4.95, observe)
    try:
        await asyncio.wait_for(asyncio.gather(*chat.tasks), 5)
    except TimeoutError as exc:
        turn = chat.turns[-1]
        exc.add_note(f"{details}, status={turn['status']}, messages={len(turn['messages'])}")
        raise
    finally:
        alarm.cancel()


def minimal(drafts, **enabled):
    data = drafts.data
    data["masks"]["m_test"] = {"name": "Monday", "text": "Язвительная подруга."}
    data["traits"]["challenge"] = 5
    data["examples"] = [{"id": "ex", "mask": "m_test", "task": "reaction",
                         "input": "Пора", "answer": "Эталон."}]
    data["reaction_options"] = {**dict.fromkeys(ReactionOptions.model_fields, False), **enabled}
    drafts.commit(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [False, True])
async def test_cancel_around_answer_commit(as_user, tmp_path, monkeypatch, recorded):
    drafts = Drafts(tmp_path / "config.json")
    studio = Studio("key", drafts)
    minimal(drafts)
    chat = Chat(as_user)
    reached = asyncio.Event()
    send = session_messages.send_question

    async def stop_at_boundary(*args, **kwargs):
        if recorded:
            await send(*args, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session_messages, "send_question", stop_at_boundary)
    monkeypatch.setattr(llm._client.chat.completions, "create",
                        AsyncMock(return_value=Fragments(['{"reaction":"Готово."}'])))
    try:
        turn = chat.submit(studio.dispatcher, drafts, "Первая", DEFAULT_MODEL, None)
        await asyncio.wait_for(reached.wait(), 5)
        task, = chat.tasks
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert turn["status"] == ("готово" if recorded else "прервано")
        assert len(turn["messages"]) == int(recorded)
        assert sum(e["text"] == "Готово." for e in session_log.iter_events()) == int(recorded)
        assert not chat.waiting and (chat.bot.id, chat.uid) not in request_runtime._active
    finally:
        await chat.bot.session.close()
        drafts.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [None, *ReactionOptions.model_fields])
async def test_reaction_options_one_at_a_time(field, as_user, tmp_path, monkeypatch):
    from bot import about, communication, mood_file, vault

    drafts = Drafts(tmp_path / "config.json")
    studio = Studio("key", drafts)
    minimal(drafts, **({field: True} if field else {}))
    chat = Chat(as_user)
    current = session.start()
    for role, text in [("user", "История-01"), ("assistant", "Реплика-02")]:
        session_log.append_required(session_id=current.id, role=role, text=text,
                                    kind="note" if role == "user" else "reaction")
    session.set_question("Реплика-02", "work", q_num=1, metadata={"source": "источник-03"})
    monkeypatch.setattr(about, "render_for_prompt", lambda: "Профиль-04")
    monkeypatch.setattr(communication, "current_guidance", lambda: "Памятка-05")
    monkeypatch.setattr(mood_file, "render_for_prompt", lambda: "Устаревшая оценка")
    monkeypatch.setattr(voice_service, "select_mask", llm.select_mask)
    calls = []

    async def create(**kwargs):
        assert session_log.find_event(current.pending_answer_event_id)["text"] == "Запись-06"
        calls.append(kwargs)
        if kwargs.get("stream"):
            return Fragments(['{"reaction":"Есть."}'])
        return reply({
            "mask": "lunar", "reason": "context", "evidence": "",
            "personality_delta": [{"aspect": "speech", "summary": "Текст", "quote": "Запись-06", "confidence": .9}],
            "sign": "+", "energy": "normal", "direction": "auto", "quality": "спокойствие",
            "dominance": "normal",
        })

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    turn = chat.submit(studio.dispatcher, drafts, "Запись-06", DEFAULT_MODEL, None)
    await settle(chat)
    assert turn["status"] == "готово"
    tasks = [s["task"] for s in turn["steps"] if s.get("task")]
    extra = {"mood": "mood", "process": "process", "auto_mask": "select_mask"}.get(field)
    assert tasks == ([extra, "reaction"] if extra else ["reaction"])
    assert len(calls) == len(tasks)
    step = turn["steps"][-1]
    assert turn["voiceName"] == ("Lunar" if field == "auto_mask" else "Monday")
    sections = {"Личность Лизы", "Маска", "Задача" if field == "task" else "Формат ответа"}
    for key, label in {"base": "Общие правила", "traits": "Характер", "speech": "Речь",
                       "examples": "Примеры"}.items():
        if field == key:
            sections.add(label)
    assert set(step["sections"]) == sections
    assert step["system"] == "\n\n".join(step["sections"].values())
    body = step["input"][0]["content"]
    assert body.count("Запись-06") == (2 if field == "process" else 1)
    if not field:
        assert body == "<<<USER_ANSWER\nЗапись-06\nUSER_ANSWER>>>"
    assert "Устаревшая оценка" not in body
    for key, marker in {"history": "История-01", "previous": "Реплика-02", "profile": "Профиль-04",
                        "guidance": "Памятка-05", "source": "источник-03",
                        "mood": "спокойствие", "process": "personality_delta"}.items():
        assert body.count(marker) == int(key == field)
    assert bool(about.pending_deltas()) == (field == "process")
    assert bool(list((vault.mood_dir() / "events").glob("*.jsonl"))) == (field == "mood")
    await chat.bot.session.close()
    drafts.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mask,name", [("observer", "Observer"), ("untouchable", "Неприкосновенна")])
async def test_manual_chat_mask_persists_and_ask_keeps_auto(tmp_path, monkeypatch, mask, name):
    studio = archived(tmp_path)
    minimal(studio.drafts)
    chat, other = studio.new_chat(), studio.new_chat()
    assert chat.reaction_mask == other.reaction_mask == "m_test"
    studio.register(chat)
    calls = AsyncMock(side_effect=[
        Fragments(['{"reaction":"Ответ."}']),
        Fragments(['{"reaction":"Второй."}']),
        Fragments(['{"question":"Что важно?", "domain":"work"}']),
    ])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    chat.submit(studio.dispatcher, studio.drafts, "Первая", DEFAULT_MODEL, mask)
    await settle(chat)
    assert other.reaction_mask == "m_test"
    await other.bot.session.close()
    await reboot(studio, chat.uid)
    studio = archived(tmp_path)
    chat = studio.chats[str(chat.uid)]
    assert chat.info()["reactionMask"] == mask
    for text, expected in [("Вторая", name), ("/ask Работа", "Lunar")]:
        turn = chat.submit(studio.dispatcher, studio.drafts, text, DEFAULT_MODEL, None)
        await settle(chat)
        assert turn["voiceName"] == expected
    assert chat.reaction_mask == mask
    assert "Общие правила" in turn["steps"][-1]["sections"]
    assert "Речь" in turn["steps"][-1]["sections"]
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_untouchable_examples_survive_minimal_mode_and_ask_menu(tmp_path, monkeypatch):
    studio = archived(tmp_path)
    minimal(studio.drafts)
    chat = studio.new_chat()
    studio.register(chat)
    calls = AsyncMock(side_effect=[
        Fragments(['{"reaction":"Скучно."}']),
        Fragments(['{"question":"Что важно?", "domain":"work"}']),
        Fragments(['{"question":"Что важно?", "domain":"work"}']),
        Fragments(['{"reaction":"Допускаю."}']),
    ])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)

    async def send(text, mask="untouchable", button=None):
        turn = chat.submit(studio.dispatcher, studio.drafts, text, DEFAULT_MODEL, mask, button)
        await settle(chat)
        assert turn["status"] == "готово"
        return turn

    first = await send("Сегодня был удивительный день.")
    assert first["messages"][0]["text"] == "Скучно."
    sections = first["steps"][-1]["sections"]
    assert set(sections) == {"Личность Лизы", "Маска", "Формат ответа"}
    assert sections["Маска"].count("# Маска ") == 1
    assert "## Улыбка Джоконды" in sections["Маска"]
    assert "## Невольная нежность" not in sections["Маска"]
    for example in ("Ты легко удивляешься.", "Очередная редакция.", "Завидная выносливость.", "Сочувствую дню."):
        assert example in sections["Маска"]
    question = await send("/ask Работа")
    assert question["voice"] == "lunar"
    menu = (await send("/ask"))["messages"][0]["id"]
    assert chat.menus[menu][0] is None
    by_button = await send("Труд", button=(menu, "ask:work"))
    assert by_button["voice"] == "lunar"
    assert "Неприкосновенна" not in by_button["steps"][-1]["system"]
    data = studio.drafts.data
    data["masks"]["untouchable"]["facets"].update(smile=False, tenderness=True)
    studio.drafts.commit(data)
    following = await send("Ответ", None)
    assert following["voice"] == "untouchable"
    system = following["steps"][-1]["system"]
    assert "## Улыбка Джоконды" not in system and "## Невольная нежность" in system
    assert "## Улыбка Джоконды" in first["steps"][-1]["system"]
    assert calls.await_count == 4
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_mixed_reaction_comparison_and_frozen_input(tmp_path, monkeypatch):
    studio = archived(tmp_path)
    drafts = studio.drafts
    full = {"revision": drafts.revision, "model": DEFAULT_MODEL, "mask": "solar"}
    minimal(drafts)
    short = {"revision": drafts.revision, "model": DEFAULT_MODEL, "mask": "m_test"}
    captured = []

    async def create(**kwargs):
        captured.append(kwargs)
        if kwargs.get("stream"):
            return Fragments(['{"reaction":"Готова."}'])
        return reply({"personality_delta": [], "sign": "+", "energy": "normal", "direction": "auto",
                      "quality": "спокойствие", "dominance": "normal"})

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    chat = studio.new_chat()
    studio.register(chat)
    turn = chat.submit(studio.dispatcher, drafts, "Запись", DEFAULT_MODEL, None)
    await settle(chat)
    assert len(captured) == 1
    number = turn["id"]
    await reboot(studio, chat.uid)
    studio = archived(tmp_path)
    chat = studio.chats[str(chat.uid)]
    for case in ({"input": "Запись", "task": "reaction"},
                 {"source": {"chat": str(chat.uid), "turn": number}}):
        for choices in ([short, full], [full, short]):
            captured.clear()
            job = Job(studio, {**case, "variants": choices})
            await job.task
            assert job.state["status"] == "готово", job.state
            assert len(captured) == 4
            for choice, variant in zip(choices, job.state["variants"], strict=True):
                body = variant["steps"][-1]["input"][0]["content"]
                if choice == short:
                    assert body == "<<<USER_ANSWER\nЗапись\nUSER_ANSWER>>>"
                    assert not job.variant_snapshot(variant["id"])["deltas"]
                else:
                    assert "спокойствие" in body and "personality_delta" in body
            job.retry(0)
            await job.task
            assert len(captured) == 5
    assert chat.replay(number)["messages"][0]["content"] == "<<<USER_ANSWER\nЗапись\nUSER_ANSWER>>>"
    await studio.shutdown(None)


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
async def test_studio_switches_apply_to_next_message(as_user, tmp_path, monkeypatch):
    drafts = Drafts(tmp_path / "drafts.json")
    studio = Studio("key", drafts)
    chat = Chat(as_user)
    data = drafts.data
    data.update(mood_enabled=False, speech_enabled=False)
    data["speech"]["ban"] = ["Принято"]
    drafts.commit(data)
    calls = AsyncMock(side_effect=[reply({"personality_delta": []}), Fragments(['{"reaction":"Принято."}'])])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    turn = chat.submit(studio.dispatcher, drafts, "Пробная запись", DEFAULT_MODEL, "lunar")
    await settle(chat)
    assert turn["steps"][0]["label"] == "Выбрано вручную"
    assert [s["task"] for s in turn["steps"][1:]] == ["process", "reaction"]
    assert "Речь" not in turn["steps"][-1]["sections"]
    assert not turn["checks"]["issues"]
    assert calls.await_count == 2
    await chat.bot.session.close()


@pytest.mark.asyncio
async def test_web_http_access_commands_sse_and_settings(tmp_path):
    async with TestClient(TestServer(create_app("testing", tmp_path / "drafts.json"))) as client:
        html = await (await client.get("/")).text()
        assert "<title>Яблонная — чат с Лизой</title>" in html
        assert 'data-panel="composition"' in html
        assert html.count('data-command="/liza"') == 1 and "/telo" not in html and "/mylouvre" not in html
        assert "/miniature" not in html
        for script in ("/app.js", "/guide.js", "/articles.js", "/prompt-map.js"):
            response = await client.get(script)
            assert response.status == 200
            assert "/miniature" not in await response.text(), script
        assert (await client.get("/prompt-map.css")).status == 200
        sticker = await client.get("/start-mirror.webp")
        assert sticker.status == 200 and sticker.content_type == "image/webp"
        assert "max-age" in sticker.headers["Cache-Control"]
        assert (await sticker.read())[8:12] == b"WEBP"
        old_photo = await client.get("/start-mirror.png")
        assert old_photo.status == 200 and (await old_photo.read()).startswith(b"\x89PNG")
        photo = await client.get("/start-mirror.jpg")
        assert photo.status == 200 and photo.content_type == "image/jpeg"
        assert "max-age" in photo.headers["Cache-Control"]
        assert (await photo.read()).startswith(b"\xff\xd8\xff")
        assert (await client.get("/api/catalog")).status == 401
        assert (await client.post("/api/login", json={"key": "testing"}, headers={"Origin": "http://elsewhere"})).status == 403
        assert (await client.post("/api/login", json={"key": "testing"})).status == 200
        commands = (await (await client.get("/api/catalog")).json())["commands"]
        assert len(commands) == 7 and "dnevnik" in commands and "miniature" not in commands
        assert not {"mylouvre", "whereismylouvre", "telo"} & commands.keys()
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        assert (await (await client.put(url + "/model", json={"model": list(MODELS)[1]})).json())["model"] == list(MODELS)[1]
        assert (await client.post(url + "/messages", json={"menu": 555, "value": "ask:any"})).status == 409
        assert (await client.post(url + "/messages", json={"model": "other", "text": "/start"})).status == 400
        response = await client.get(url + "/events")
        assert await response.content.readline() == b"event: snapshot\n"
        assert (await client.post(url + "/messages", json={"text": "/start"})).status == 202
        async with asyncio.timeout(4):
            while b"/start-mirror.jpg" not in await response.content.readline():
                pass
        response.close()
        assert (await client.put("/api/settings", json={"revision": "outdated"})).status == 409


@pytest.mark.asyncio
async def test_removed_commands_cannot_change_saved_location(as_user, tmp_path, weather_http):
    studio = Studio("key", Drafts(tmp_path / "draft.json"))
    groups = studio.drafts.view()["groups"]
    retired = ("/telo", "/mylouvre", "/whereismylouvre")
    assert not set(retired) & groups.keys()
    chat = Chat(as_user)
    path = userctx.user_root() / "_louvre.json"
    path.write_text('{"latitude": 50.12, "longitude": 31.45}')
    for command in retired:
        turn = chat.submit(studio.dispatcher, studio.drafts, command, DEFAULT_MODEL, None)
        await settle(chat)
        assert not turn["steps"] and "Не знаю такой команды" in turn["messages"][0]["text"]
    assert json.loads(path.read_text())["latitude"] == 50.12
    weather_http.get.assert_not_called()
    assert not session_log.iter_events()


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
    studio = archived(tmp_path)
    chat = Chat(as_user)
    studio.register(chat)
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
    await reboot(studio, as_user)
    studio = archived(tmp_path)
    chat = studio.chats[str(as_user)]
    turn = chat.turns[-1]
    assert calls.await_count == fail_at + 1
    assert chat.retry(studio.dispatcher, turn["id"])
    assert not chat.retry(studio.dispatcher, turn["id"])
    await settle(chat)
    assert len(chat.turns) == 1
    assert turn["status"] == "готово" and turn["messages"][-1]["text"] == "Я запомнила."
    assert not chat.retry(studio.dispatcher, turn["id"])
    events = list(session_log.iter_events())
    assert len(events) == 2 and events[0] == raw[0]
    await studio.shutdown(None)


def archived(path):
    return Studio("key", Drafts(path / "draft.json"), history=history.History(path / "chats.sqlite3"))


def acquisition():
    return Fragments([json.dumps({"reaction": "Беру.", "exhibit": {
        "title": "Игла", "fragment": "Он оставил иголку.", "comment": "Так он согласился.",
    }}, ensure_ascii=False)])


@pytest.mark.asyncio
async def test_notebook_and_collection_http(tmp_path, monkeypatch):
    app = create_app("testing", tmp_path / "settings.json")
    studio = app.middlewares[0].__self__
    minimal(studio.drafts, history=True, previous=True)
    calls = AsyncMock(side_effect=[
        acquisition(), reply({"text": "Закрытая страница."}), reply({"text": "Здесь висит иголка."}),
        Fragments(['{"reaction":"Нет.","exhibit":null}']), Fragments(['{"reaction":"Улика."}']),
        reply({"wrong": 1}), reply({"wrong": 1}), reply({"text": "Новая страница."}),
    ])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    async with TestClient(TestServer(app), read_bufsize=2**20) as client:
        await client.post("/api/login", json={"key": "testing"})
        cid = (await (await client.post("/api/chats", json={})).json())["id"]
        cid2 = (await (await client.post("/api/chats", json={})).json())["id"]
        url, other = ("/api/chats/" + i for i in (cid, cid2))
        chat = studio.chats[cid]

        async def send(text="/dnevnik", mask="collector", expected=200):
            response = await client.post(url + "/messages", json={"text": text, "mask": mask})
            assert response.status == expected, await response.text()
            await settle(chat)
            if expected == 200:
                return (await response.json())["diary"]

        assert await send() == "disabled"
        await send("Он оставил иголку.", expected=202)
        assert calls.await_count == 1
        assert (await client.put(url + "/diary", json={"enabled": True})).status == 200
        assert await (await client.get(other + "/diary")).json() == {"enabled": False, "pages": []}
        assert sorted(await asyncio.gather(send(), send())) == ["created", "existing"]
        assert len(chat.turns) == 1 and calls.await_count == 2
        page, = (await (await client.get(url + "/diary")).json())["pages"]
        assert page["text"] == "Закрытая страница." and page["turn"] == chat.turns[0]["id"]
        trace = f"/diary/{page['turn']}/trace"
        assert (await client.get(other + trace)).status == 400
        step, = await (await client.get(url + trace)).json()
        assert step["task"] == "lisa-diary" and step["temperature"] == .8
        assert step["model"] and step["ms"] >= 0
        assert step["system"] == calls.await_args.kwargs["messages"][0]["content"]
        context = json.loads(step["input"][0]["content"])
        assert context["conversation"][0]["mask"] == "Коллекционерша" and not context["pages"]
        item, = await (await client.get(url + "/collection")).json()
        assert item["title"] == "Игла" and item["created"] and item["turn"] == page["turn"]
        assert await (await client.get(other + "/collection")).json() == []
        assert (await client.post(other + "/collection/tour", json={})).status == 400
        assert calls.await_count == 2
        tour = await (await client.post(url + "/collection/tour", json={})).json()
        assert tour["text"] == "Здесь висит иголка."
        assert json.loads(calls.await_args.kwargs["messages"][1]["content"]) == {"exhibits": [books.dated(item)]}
        await send("Новая работа", expected=202)
        await send("Шесть шуток", "envy", 202)
        assert await (await client.get(url + "/collection")).json() == [item]
        assert calls.await_count == 5
        for call in calls.await_args_list[3:]:
            assert "Закрытая страница" not in str(call) and "Здесь висит" not in str(call)
        assert "Закрытая страница" not in str(chat.turns)
        await send(expected=502)
        assert studio.history.pages(chat.uid) == [page]
        assert await send() == "created" and await send() == "existing"
        data = json.loads(calls.await_args.kwargs["messages"][1]["content"])
        assert [t["author"] for t in data["conversation"]] == ["Новая работа", "Шесть шуток"]
        assert data["pages"] == [books.dated({"created": page["created"], "text": page["text"]})]
        assert calls.await_count == 8
        state = await (await client.put(url + "/diary", json={"enabled": False})).json()
        assert len(state["pages"]) == 2 and await send() == "disabled"
        assert calls.await_count == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("erase", ["leta", "delete", "expiry"])
async def test_books_survive_restart_until_chat_erased(tmp_path, monkeypatch, erase):
    studio = archived(tmp_path)
    minimal(studio.drafts)
    chat = studio.new_chat()
    studio.register(chat)
    chat.diary_enabled = True
    calls = AsyncMock(side_effect=[acquisition(), reply({"text": "Личная запись."})])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    chat.submit(studio.dispatcher, studio.drafts, "Он оставил иголку.", DEFAULT_MODEL, "collector")
    await settle(chat)
    assert await books.diary(chat, studio.drafts, DEFAULT_MODEL) == "created"
    uid = chat.uid
    await reboot(studio, uid)
    studio = archived(tmp_path)
    chat = studio.chats[str(uid)]
    assert chat.diary_enabled and await books.diary(chat, studio.drafts, DEFAULT_MODEL) == "existing"
    assert studio.history.pages(uid)[0]["text"] == "Личная запись."
    assert len(books.collection(chat)) == 1 and calls.await_count == 2
    if erase == "leta":
        chat.submit(studio.dispatcher, studio.drafts, f"/leta УДАЛИТЬ {uid}", DEFAULT_MODEL, None)
        await settle(chat)
    elif erase == "delete":
        await studio.remove(chat)
    else:
        monkeypatch.setattr(server, "now_ms", lambda: chat.last_at + RETENTION_MS)
        await studio.expire()
    assert not books.collection(chat) and not studio.history.pages(uid)
    assert not studio.history.db.execute("SELECT uid FROM turns").fetchall()
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_private_context_limits_and_lab_isolation(tmp_path, monkeypatch):
    studio = archived(tmp_path)
    minimal(studio.drafts)
    chat = studio.new_chat()
    studio.register(chat)
    calls = AsyncMock(side_effect=[acquisition(), acquisition(), acquisition(), reply({"text": "Моё."}),
                                   reply({"text": "Без воспоминаний."})])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    chat.diary_enabled = True
    assert await books.diary(chat, studio.drafts, DEFAULT_MODEL) == "empty"
    turn = chat.submit(studio.dispatcher, studio.drafts, "Он оставил иголку.", DEFAULT_MODEL, "collector")
    await settle(chat)
    variant = {"model": DEFAULT_MODEL, "mask": "collector"}
    job = Job(studio, {"source": {"chat": str(chat.uid), "turn": turn["id"]}, "variants": [variant]})
    await job.task
    assert job.state["variants"][0]["answer"] == "Беру."
    assert "exhibit" not in job.state["variants"][0]
    job = Job(studio, {"cases": ["base-0-0"], "variants": [variant]}, report=True)
    await job.task
    assert len(books.collection(chat)) == 1 and not studio.history.pages(chat.uid)
    for number in range(9):
        chat.turns.append(dict(turn, id=chat.allocate(), input=str(number)))
        studio.history.add_page(chat.uid, {"turn": chat.turns[-1]["id"], "created": 0, "text": str(number)}, [])
    chat.turns.append(dict(turn, id=chat.allocate(), input="А"*30_000))
    assert await books.diary(chat, studio.drafts, DEFAULT_MODEL) == "created"
    context = json.loads(calls.await_args.kwargs["messages"][1]["content"])
    assert [p["text"] for p in context["pages"]] == list("2345678")
    last, = context["conversation"]
    assert len(last["author"] + last["lisa"]) == books.TRANSCRIPT_LIMIT
    data = studio.drafts.data
    data["lisa_diary"].update(memory=0, temperature=1.1)
    studio.drafts.commit(data)
    chat.turns.append(dict(turn, id=chat.allocate(), input="Сегодня"))
    assert await books.diary(chat, studio.drafts, DEFAULT_MODEL) == "created"
    assert not json.loads(calls.await_args.kwargs["messages"][1]["content"])["pages"]
    assert calls.await_args.kwargs["temperature"] == 1.1
    await studio.shutdown(None)


async def reboot(studio, uid):
    # Эмулируем потерю tmpfs и оперативной памяти при пересоздании контейнера.
    await studio.shutdown(None)
    userctx.set_user(uid)
    session.clear()
    shutil.rmtree(userctx.root_for(uid))


@pytest.mark.asyncio
async def test_archive_preserves_chat_inspector_and_replay(as_user, tmp_path, monkeypatch):
    def reply_stream():
        return Fragments(['{"question":"Что важно?", "domain":"work"}'])

    calls = AsyncMock(side_effect=[reply_stream(), reply_stream()])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    studio = archived(tmp_path)
    chat = Chat(as_user)
    studio.register(chat)
    model = list(MODELS)[-1]
    turn = chat.submit(studio.dispatcher, studio.drafts, "/ask Сегодня", model, "solar")
    await settle(chat)
    assert turn["status"] == "готово" and turn["steps"] and turn["voiceName"]
    raw = list(session_log.iter_events())
    assert raw
    info = chat.info()
    await reboot(studio, as_user)
    studio = archived(tmp_path)
    chat = studio.chats[str(as_user)]
    assert chat.info() == info and chat.turns == [turn]
    assert list(session_log.iter_events()) == raw and session.get()
    assert studio.list_chats("ВАЖНо") == [info] and not studio.list_chats("чужое")
    job = Job(studio, {"source": {"chat": info["id"], "turn": turn["id"]},
                       "variants": [{"model": model, "mask": "lunar", "revision": 1}]})
    studio.jobs[job.id] = job
    await job.task
    assert calls.await_count == 2
    assert calls.await_args_list[0].kwargs["messages"][1:] == calls.await_args_list[1].kwargs["messages"][1:]
    second = chat.submit(studio.dispatcher, studio.drafts, "/ask", model, "lunar")
    await settle(chat)
    assert second["id"] > turn["messages"][-1]["id"] and chat.menus
    await reboot(studio, as_user)
    studio = archived(tmp_path)
    restored = studio.chats[info["id"]]
    assert restored.menus == chat.menus and restored.model == model
    restored.submit(studio.dispatcher, studio.drafts, f"/leta УДАЛИТЬ {as_user}", model, None)
    await settle(restored)
    assert not studio.list_chats() and not list(studio.history.load(studio.drafts))
    assert not studio.history.db.execute("SELECT uid FROM turns").fetchall()
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_fork_keeps_earlier_inspector_without_later_messages(tmp_path, monkeypatch):
    calls = AsyncMock(side_effect=[Fragments(['{"question":"Как дела?", "domain":"work"}']) for _ in range(3)])
    monkeypatch.setattr(llm._client.chat.completions, "create", calls)
    studio = archived(tmp_path)
    source = studio.new_chat()
    studio.register(source)
    for text in ("/ask Первый", "/ask Второй", "/help"):
        source.submit(studio.dispatcher, studio.drafts, text, DEFAULT_MODEL, "solar")
        await settle(source)
    first, second, _ = source.turns
    job = Job(studio, {"source": {"chat": str(source.uid), "turn": second["id"]},
                       "variants": [{"model": DEFAULT_MODEL, "mask": "lunar"}]})
    await job.task
    child = studio.new_chat()
    await fork(job.snapshot, job.choices[0], job.state["variants"][0], child, source)
    studio.register(child)
    child.save(*child.turns, checkpoint=True)
    await studio.remove(source)
    await reboot(studio, child.uid)
    studio = archived(tmp_path)
    restored, = studio.chats.values()
    original, winner = restored.turns
    assert original == first and original["steps"] and winner["voiceName"] == "Lunar"
    assert restored.replay(first["id"])["text"] == first["input"]
    assert restored.replay(second["id"])["text"] == second["input"]
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_archive_interrupted_generation_and_retention(tmp_path, monkeypatch):
    studio = archived(tmp_path)
    chat = studio.new_chat()
    studio.register(chat)
    turn = {"id": chat.allocate(), "input": "Текст", "messages": [], "status": "выполняется",
            "preview": "Начало", "steps": [{"status": "выполняется"}]}
    chat.turns.append(turn)
    chat.save(turn, checkpoint=True)
    expiry = chat.last_at + RETENTION_MS
    await reboot(studio, chat.uid)
    monkeypatch.setattr(history, "now_ms", lambda: expiry - 1)
    studio = archived(tmp_path)
    restored = studio.chats[str(chat.uid)]
    interrupted, = restored.turns
    assert interrupted["status"] == interrupted["steps"][0]["status"] == "прервано"
    assert interrupted["partial"] == "Начало" and not restored.tasks
    monkeypatch.setattr(server, "now_ms", lambda: expiry)
    assert not studio.list_chats()
    assert studio.available_chat(str(chat.uid)) is None
    await studio.expire()
    assert not studio.chats and not userctx.root_for(chat.uid).exists()
    old = studio.new_chat()
    studio.register(old)
    old.last_at = expiry - RETENTION_MS
    old.save()
    await reboot(studio, old.uid)
    monkeypatch.setattr(history, "now_ms", lambda: expiry)
    studio = archived(tmp_path)
    assert not studio.chats
    await studio.shutdown(None)


@pytest.mark.asyncio
async def test_chat_management_is_private_and_does_not_extend_ttl(tmp_path):
    path = tmp_path / "settings.json"
    async with TestClient(TestServer(create_app("test", path))) as client:
        assert (await client.get("/api/chats")).status == 401
        await client.post("/api/login", json={"key": "test"})
        chat = await (await client.post("/api/chats", json={})).json()
        other = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        for invalid in ("", " " * 2, "я" * 121, 123):
            assert (await client.patch(url, json={"title": invalid})).status == 400
        saved = await (await client.patch(url, json={"title": " Отпуск "})).json()
        assert saved == {**chat, "title": "Отпуск"}
        assert saved["expiresAt"] - saved["lastAt"] == 30 * 86400000
        assert await (await client.get("/api/chats", params={"q": "ОТП"})).json() == [saved]
    async with TestClient(TestServer(create_app("test", path))) as client:
        assert (await client.delete(url, json={})).status == 401
        await client.post("/api/login", json={"key": "test"})
        assert saved in await (await client.get("/api/chats")).json()
        assert (await client.delete(url, json={})).status == 200
        assert (await client.get(url + "/events")).status == 404
    async with TestClient(TestServer(create_app("test", path))) as client:
        await client.post("/api/login", json={"key": "test"})
        assert await (await client.get("/api/chats")).json() == [other]


@pytest.mark.asyncio
async def test_provider_retries_only_transient_catalog_failures():
    lookup = AsyncMock(side_effect=[httpx.ConnectError("DNS"), SimpleNamespace(data=[]), ValueError()])
    client = SimpleNamespace(models=SimpleNamespace(list=lookup))
    result = await provider.probe(client)
    assert result["ok"] and result["firstError"] == "dns" and result["attempts"] == 2
    result = await provider.probe(client)
    assert not result["ok"] and result["attempts"] == 1 and lookup.await_count == 3


@pytest.mark.asyncio
async def test_context_edits_preserve_turn_trace_and_replay(tmp_path, monkeypatch, weather_http):
    from bot.devweb.apples import AppleDrafts
    from bot.services import answer_context

    drafts = AppleDrafts(tmp_path / "draft.json")
    storage = history.History(tmp_path / "chats.sqlite3")
    studio = Studio("key", drafts, history=storage)
    chat, other = studio.new_chat(), studio.new_chat()
    studio.register(chat)
    studio.register(other)

    async def complete(**kwargs):
        if kwargs.get("stream"):
            return Fragments([json.dumps({"text": "Помню.", "mood": "радость"})])
        return reply({"mask": "plain"})

    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)
    try:
        turn = chat.submit(studio.dispatcher, drafts, "Привет", DEFAULT_MODEL, None)
        await settle(chat)
        mid = turn["messages"][-1]["id"]
        replay = chat.replay(turn["id"])
        trace = json.dumps({k: v for k, v in turn.items() if k != "messages"}, sort_keys=True)
        for action in ("open", "time", "memory", "history", "circumstances", "save"):
            message = turn["messages"][-1]
            value = next(b["value"] for b in message["buttons"] if b["value"].startswith("ctx:"+action))
            assert await chat.edit_context(studio.dispatcher, drafts, turn, message, value)
            assert len(chat.turns) == 1 and model.await_count == 2 and not weather_http.get.called
            assert json.dumps({k: v for k, v in turn.items() if k != "messages"}, sort_keys=True) == trace
        assert chat.replay(turn["id"]) == replay
        restored = Studio("key", drafts, history=storage)
        chat = restored.chats[str(chat.uid)]
        with userctx.user_scope(other.uid):
            assert answer_context.current(other.bot.id, "reaction") == ["history", "memory", "time", "circumstances"]
        with userctx.user_scope(chat.uid):
            assert answer_context.current(chat.bot.id, "reaction") == []
        assert chat.replay(turn["id"]) == replay
        assert any(b["value"] == "ctx:redo" for b in chat.turns[-1]["messages"][-1]["buttons"])
        redo = chat.submit(restored.dispatcher, drafts, "Привет", DEFAULT_MODEL, None, (mid, "ctx:redo"))
        await settle(chat)
        assert redo["context"] == {} and len(redo["steps"]) == 2
        assert json.loads(redo["steps"][-1]["input"][0]["content"]) == {"message": "Привет"}
        assert len(chat.turns) == 2 and chat.turns[0]["messages"][0]["text"] == "Помню."
    finally:
        storage.db.close()
        drafts.db.close()
