"""Новые точки входа. Транспорт подменён, маршрутизация и проверка JSON настоящие."""
import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import Message, Update
from aiohttp.test_utils import TestClient, TestServer

from bot import apple_telegram, llm, request_runtime, session, session_log, users
from bot.devweb.apples import AppleDrafts, create_app
from bot.devweb.settings import DEFAULT_MODEL
from bot.errors import LLMFormatError
from bot.services import apples, garden_weather, louvre

OBSOLETE = {"mood": "зависть", "form": "direct", "text": "Как тебе везёт!"}
REACTION = {"mood": "восторг", "text": "Надела бы корону."}
OLD_MASK = """О человеческих чувствах ты порой говоришь с нежной старомодной
деликатностью. В быту свободно пользуешься простонародным словцом.
Начинай хоть с середины. Можно назвать точный час венчания
и пропустить имя жениха. Доверь читателю остальное. Если смешно,
сохраняй полную серьёзность. Можешь закончить на самом происшествии."""
ENTRY = {"mood": "каприз", "text": "Нужен кардинал."}


def test_reference_corpus_is_complete_in_every_mode_and_legacy_drafts():
    from bot.services.apples import EXAMPLES_FILE, MASK, MASK_FILE

    edition = apples.baseline()
    grouped = edition.prompts[EXAMPLES_FILE]
    entries = apples.reference_lines(grouped)
    assert len(entries) == len(set(entries)) == 103
    assert grouped.count("## ") == 13
    assert "Ревела белугой весь день!" in entries
    assert "Ревела белугой. Весь день!" in entries
    assert "Дождь кончился.\nПошли сухие плечи." in entries
    data = edition.model_dump()
    data["reaction_options"]["examples"] = False
    data["prompts"][EXAMPLES_FILE] = "\n\n".join(entries)
    data["masks"][MASK]["text"] = data["prompts"][MASK_FILE] = OLD_MASK
    restored = apples.AppleEdition.model_validate(data)
    for mode in apples.MODES:
        prompt = "\n\n".join(restored.sections(mode).values())
        assert prompt.count(grouped.strip()) == 1
        assert "103 эталонные реплики" in prompt
        assert "без прямого обращения к читателю" in prompt
        assert "direct" not in prompt and '"form"' not in prompt
        for detail in (
            "неуёмное участие в чужих судьбах", "расточительная щедрость", "пристрастие к вещам",
            "художественное самодурство", "бесцеремонная нежность", "эмоциональная неумеренность",
            "страх перед свободой", "беспорядочность письма", "нежная антикварность", "простонародность",
            "противоречить себе", "чешутся лопатки", "а с пола видно море!", "сидела весь день.",
        ):
            assert detail in prompt.lower()
    data["prompts"][EXAMPLES_FILE] = data["prompts"][EXAMPLES_FILE].replace(entries[0], "Моя редакция.")
    data["masks"][MASK]["text"] = data["prompts"][MASK_FILE] = "Свой голос."
    custom = apples.AppleEdition.model_validate(data)
    assert custom.masks[MASK].text == "Свой голос."
    assert apples.reference_lines(custom.prompts[EXAMPLES_FILE]) == ["Моя редакция.", *entries[1:]]


def test_upgrade_studio_keeps_edits_and_original_version(tmp_path):
    path = tmp_path / "trials.json"
    drafts = AppleDrafts(path)
    previous = drafts.data
    previous["prompts"]["core/lisa.md"] = "Характер в моей редакции."
    previous["prompts"][apples.MASK_FILE] = previous["masks"]["apples"]["text"] = OLD_MASK
    previous["traits"]["challenge"] = 5
    previous["speech"]["advice"] = "допустимы"
    with drafts.db:
        drafts.db.execute("UPDATE versions SET data=? WHERE id=1", (json.dumps(previous),))
    drafts.db.close()

    for _ in range(2):
        drafts = AppleDrafts(path)
        assert drafts.revision == 2
        assert json.loads(drafts.db.execute("SELECT data FROM versions WHERE id=1").fetchone()[0]) == previous
        assert drafts.edition.masks["apples"].text == apples.baseline().prompts[apples.MASK_FILE]
        assert drafts.edition.prompts["core/lisa.md"] == "Характер в моей редакции."
        parts = drafts.edition.sections("reaction")
        assert "по-своему" in parts["Характер"] and "советы — допустимы" not in str(parts)
        drafts.db.close()


@pytest.mark.asyncio
async def test_all_examples_for_each_request_and_format_retry(stub_completion):
    apples.validate_prompts()
    model = AsyncMock(side_effect=[OBSOLETE, REACTION, {}, {}])
    stub_completion(model)
    result = await apples.generate("reaction", text="В парке")
    assert result == REACTION
    assert model.await_count == 2
    with pytest.raises(LLMFormatError):
        await apples.generate("free")
    assert model.await_count == 4
    for i, call in enumerate(model.await_args_list):
        system, data = call.args[1]
        assert apples._source(apples.EXAMPLES_FILE).strip() in system["content"]
        assert json.loads(data["content"]) == ({"message": "В парке"} if i < 2 else {})
    for mode, kwargs in [("free", {"text": "ввод"}), ("reaction", {}), ("weather", {}), ("other", {})]:
        with pytest.raises(ValueError):
            await apples.generate(mode, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("lat,month,expected", [(59, 12, "зима"), (-33, 12, "лето"),
                                                 (30, 3, "весна"), (-30, 3, "осень")])
async def test_local_season_and_privacy(weather_http, lat, month, expected):
    weather_http.data["current"]["time"] = f"2026-{month:02d}-01T00:15"
    w = await garden_weather.conditions(louvre.Point(latitude=lat, longitude=42.123456))
    assert w["season"] == expected and w["local_time"].endswith("00:15")
    assert weather_http.get.call_args.kwargs["params"]["longitude"] == "42.12"
    assert "longitude" not in w and "latitude" not in w


@pytest_asyncio.fixture
async def tg(as_user, monkeypatch):
    await request_runtime.shutdown()
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    calls = []
    counter = itertools.count(1)

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendMessage):
            calls.append(method)
            return Message.model_validate({
                "message_id": 1000 + len(calls), "date": 10,
                "chat": {"id": as_user, "type": "private"}, "text": method.text,
            }).as_(bot)
        return True

    bot = Bot("1:local", session=AsyncMock(side_effect=transport))
    dp = apple_telegram.router.parent_router
    if not dp:
        dp = Dispatcher()
        dp.include_router(apple_telegram.router)

    async def feed(text, *, uid=as_user, tap=None):
        n = next(counter)
        author = {"id": uid, "first_name": "Читатель", "is_bot": False}
        msg = {"chat": {"id": uid, "type": "private"}, "message_id": tap or n, "date": 10}
        if tap:
            data = {"callback_query": {"id": str(n), "chat_instance": "demo", "data": text,
                                       "from": author, "message": {**msg, "text": "Ответ"}}}
        else:
            data = {"message": {**msg, "from": author, **({"text": text} if isinstance(text, str) else text)}}
        await dp.feed_update(bot, Update.model_validate({"update_id": n, **data}))

    yield SimpleNamespace(feed=feed, bot=bot, calls=calls, uid=as_user)
    await request_runtime.shutdown()


@pytest.mark.asyncio
async def test_owner_single_reaction_stale_buttons_and_no_history(tg, stub_completion, weather_http):
    steps = []

    async def answer(task, messages, **_):
        steps.append((task, json.loads(messages[1]["content"])))
        if task == "lisa_reaction":
            assert session_log.iter_events()[-1]["text"] == steps[-1][1]["message"]
        return REACTION

    stub_completion(answer)
    await tg.feed("Посторонний", uid=tg.uid + 1)
    await tg.feed("/ask")
    await tg.feed("/dnevnik")
    await tg.feed("/mirror")
    assert not steps and not session_log.iter_events()
    await tg.feed("Первая")
    assert tg.calls[-1].text == REACTION["text"]
    mid = 1000 + len(tg.calls)
    assert tg.calls[-1].reply_markup is None
    events = session_log.iter_events()
    assert events[-1]["metadata"]["answer_to"] == events[-2]["event_id"]
    assert "form" not in events[-1]["metadata"]
    for button in ("voice:lunar", "lisa:direct", "lisa:indirect"):
        await tg.feed(button, tap=mid, uid=tg.uid + 1)
        await tg.feed(button, tap=mid)
    assert session_log.iter_events() == events and len(steps) == 1
    await tg.feed("Вторая")
    assert steps == [("lisa_reaction", {"message": "Первая"}), ("lisa_reaction", {"message": "Вторая"})]
    assert len([e for e in session_log.iter_events() if e["role"] == "user"]) == 2
    assert not weather_http.get.called


@pytest.mark.asyncio
async def test_telegram_weather_and_free(tg, stub_completion, weather_http):
    model = AsyncMock(return_value=ENTRY)
    stub_completion(model)
    await tg.feed("/liza")
    assert model.await_args.args[1][1]["content"] == "{}"
    assert tg.calls[-1].text == ENTRY["text"] and not weather_http.get.called
    location = {"location": {"latitude": -33.44567, "longitude": 42.123456}}
    await tg.feed(location)
    assert louvre.garden() == louvre.PETERSBURG
    await tg.feed("/mylouvre")
    await tg.feed(location)
    await tg.feed("/telo")
    assert weather_http.get.call_args.kwargs["params"]["latitude"] == "-33.45"
    assert json.loads(model.await_args.args[1][1]["content"])["weather"]["season"] == "лето"
    assert "42.123456" not in str(session_log.iter_events()) + str(model.await_args)
    weather_http.response.status = 503
    await tg.feed("/telo")
    assert model.await_count == 2 and "/liza" in tg.calls[-1].text


@pytest.mark.asyncio
async def test_pending_uses_only_original_message(tg, stub_completion):
    model = AsyncMock(side_effect=[{}, {}, REACTION])
    stub_completion(model)
    await tg.feed("Невеста")
    event_id = session.get().pending_answer_event_id
    assert event_id and request_runtime.can_recover(tg.bot.id, event_id)
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    await apple_telegram.restore_reaction(tg.bot)
    assert not session.get().pending_answer_event_id
    assert model.await_count == 3
    assert model.await_args.args[0] == "lisa_reaction"
    assert json.loads(model.await_args.args[1][1]["content"]) == {"message": "Невеста"}
    assert tg.calls[-1].text == REACTION["text"]


@pytest.mark.asyncio
async def test_web_inspector_history_and_place(tmp_path, monkeypatch, weather_http):
    class Stream:
        def __init__(self, result):
            self.data = json.dumps(result)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=self.data))])

    async def complete(**kwargs):
        task_input = json.loads(kwargs["messages"][1]["content"])
        if "message" in task_input:
            assert any(e["text"] == task_input["message"] for e in session_log.iter_events())
            return Stream(REACTION)
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(ENTRY)))
        return SimpleNamespace(choices=[choice], id="response")

    model = AsyncMock(side_effect=complete)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)
    async with TestClient(TestServer(create_app("key", tmp_path))) as client:
        assert (await client.get("/api/catalog")).status == 401
        assert (await client.post("/api/login", json={"key": "key"})).status == 200
        html = await (await client.get("/")).text()
        assert "Что обсудим?" in html and 'data-panel="masks"' in html and 'data-panel="arena"' in html
        catalog = await (await client.get("/api/catalog")).json()
        assert catalog["masks"] == {"apples": "Лиза в яблоках"}
        assert set(catalog["commands"]) == {"mylouvre", "liza", "telo"}
        settings = await (await client.get("/api/settings")).json()
        assert set(settings["masks"]) == {"apples"}
        assert not settings["reaction_options"]["history"]
        payload = {"revision": settings["revision"], "path": apples.MASK_FILE, "text": "Говори коротко."}
        settings = await (await client.put("/api/settings", json=payload)).json()
        assert settings["masks"]["apples"]["text"].strip() == payload["text"]
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        assert (await client.post(url + "/messages", json={"mask": "solar", "text": "Альбом"})).status == 400
        assert (await client.put(url + "/reaction-mask", json={"mask": "lunar"})).status == 400
        assert (await client.post(url + "/diary", json={})).status != 200

        async def send(**data):
            response = await client.post(url + "/messages", json={"model": DEFAULT_MODEL, **data})
            assert response.status == 202
            number = (await response.json())["turn"]
            # Первый SSE-снимок содержит все ходы с полными промптами инспектора.
            async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
                async with asyncio.timeout(6):
                    async for line in stream.content:
                        if line.startswith(b"data: "):
                            value = json.loads(line[6:])
                            turn = value["turns"][-1] if "turns" in value else value
                            if turn.get("id") == number and turn.get("status") == "готово":
                                return turn

        turn = await send(text="Альбом")
        assert turn["mood"] == REACTION["mood"] and "form" not in turn and turn["voice"] == "apples"
        assert len(turn["steps"]) == 1 and payload["text"] in turn["steps"][0]["system"]
        assert not weather_http.get.called
        msg = turn["messages"][-1]
        assert not msg.get("buttons")
        for button in ("lisa:direct", "lisa:indirect"):
            stale = await client.post(url + "/messages", json={"menu": msg["id"], "value": button})
            assert stale.status == 409
        assert model.await_count == 1
        entry = await send(text="/liza")
        assert json.loads(entry["steps"][0]["input"][0]["content"]) == {}
        place = {"latitude": -33.44567, "longitude": 42.123456}
        assert (await client.put("/api/place", json=place)).status == 200
        weather = await send(text="/telo")
        step = weather["steps"][0]
        assert json.loads(step["input"][0]["content"])["weather"]["season"] == "лето"
        assert step["result"] == ENTRY
        assert "42.123456" not in str(step) and "Альбом" not in str(step)
        weather_http.response.status = 503
        failed = await send(text="/telo")
        assert "Погода" in failed["messages"][0]["text"] and model.await_count == 3
        assert (await client.put("/api/place", json={**place, "latitude": 99})).status == 400
        assert not (await send(text="/mirror"))["steps"]
        assert model.await_count == 3
    async with TestClient(TestServer(create_app("fresh", tmp_path))) as client:
        await client.post("/api/login", json={"key": "fresh"})
        catalog = await (await client.get("/api/catalog")).json()
        assert len(catalog["chats"]) == 1 and catalog["chats"][0]["reactionMask"] == "apples"
        assert (await (await client.get("/api/place")).json())["point"] == place
        monkeypatch.setattr("bot.devweb.server.now_ms", lambda: chat["lastAt"] + 31 * 86_400_000)
        assert not (await (await client.get("/api/catalog")).json())["chats"]


@pytest.mark.asyncio
async def test_old_chat_keeps_text_without_controls_or_callback_retry(tmp_path):
    from bot.devweb.chat import now_ms
    from bot.devweb.history import History, _pack

    drafts = AppleDrafts(tmp_path / "settings.json")
    history = History(tmp_path / "chats.sqlite3")
    state = {"title": "Старая проба", "model": DEFAULT_MODEL, "next": 3, "renamed": False,
             "menus": {"2": ["apples", DEFAULT_MODEL]},
             "retry": {"update": {"callback_query": {"data": "lisa:direct"}}}}
    turn = {"id": 1, "mask": "apples", "status": "ошибка", "retryable": True,
            "messages": [{"id": 2, "text": "Старая реплика.", "buttons": [{"value": "lisa:direct"}]}]}
    with history.db:
        history.db.execute("INSERT INTO chats VALUES(?,?,?,NULL)", (87654, now_ms(), _pack(state)))
        history.db.execute("INSERT INTO turns VALUES(?,?,?,NULL)", (87654, 1, _pack(turn)))
    chat, = history.load(drafts)
    try:
        assert not chat.menus and chat.last_failure is None
        assert not chat.turns[0].get("retryable")
        assert chat.turns[0]["messages"] == [{"id": 2, "text": "Старая реплика."}]
    finally:
        await chat.bot.session.close()
        history.db.close()
        drafts.db.close()


@pytest.mark.asyncio
async def test_apple_arena_isolated_and_old_masks_blocked(tmp_path, monkeypatch):
    from bot.devweb.lab import Job
    from bot.devweb.server import Studio

    drafts = AppleDrafts(tmp_path / "settings.json")
    studio = Studio("key", drafts)
    try:
        payload = {"task": "reaction", "input": "Новая запись", "context": "Запрещённая история",
                   "variants": [{"mask": "apples", "model": DEFAULT_MODEL, "traits": drafts.data["traits"]}]}
        with pytest.raises(ValueError):
            Job(studio, {**payload, "variants": [{"model": DEFAULT_MODEL, "mask": "solar"}]})

        async def complete(self, client, task, messages, temp):
            from bot.devweb.generation import Prepared

            assert task == "lisa_reaction"
            assert json.loads(messages[1]["content"]) == {"message": payload["input"]}
            assert apples._source(apples.EXAMPLES_FILE).strip() in messages[0]["content"]
            assert "direct" not in messages[0]["content"]
            if self.prepare_only:
                self.chat.replays[1] = {"text": payload["input"], "domain": None, "task": "reaction", "form": "direct"}
                raise Prepared()
            self.turn["steps"].append({})
            return SimpleNamespace(raw=json.dumps(REACTION), model="local")

        monkeypatch.setattr("bot.devweb.generation.Experiment.generate", complete)
        job = Job(studio, payload)
        await job.task
        assert job.state["variants"][0]["answer"] == REACTION["text"]
    finally:
        await studio.shutdown(None)
