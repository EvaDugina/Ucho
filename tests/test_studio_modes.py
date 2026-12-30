"""Проверяем серверные права и имитацию событий без сети и рабочего архива."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import llm
from bot.devweb.apples import create_app
from bot.groups.state import MOSCOW

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def browser(path):
    async with TestClient(TestServer(create_app("key", path))) as client:
        assert (await client.post("/api/login", json={"key": "key"})).status == 200
        yield client


async def create(client, mode):
    response = await client.post("/api/chats", json={"mode": mode})
    assert response.status == 201, await response.text()
    return "/api/chats/" + (await response.json())["id"]


async def send(client, url, text):
    response = await client.post(url + "/messages", json={"text": text, "mode": "owner"})
    number = (await response.json())["turn"]
    async with client.get(url + "/events", read_bufsize=1024 * 1024) as stream:
        async with asyncio.timeout(5):
            async for line in stream.content:
                if line.startswith(b"data: "):
                    value = json.loads(line[6:])
                    turn = value["turns"][-1] if "turns" in value else value
                    if turn.get("id") == number and turn.get("status") == "готово":
                        return turn


async def test_private_roles_survive_restart(tmp_path):
    async with browser(tmp_path) as client:
        owner = await create(client, "owner")
        guest = await create(client, "public")
        assert (await client.post("/api/chats", json={"mode": "admin"})).status == 400
        assert len((await send(client, guest, "/start"))["messages"]) == 2
        assert (await send(client, owner, "/ask"))["messages"][0]["buttons"]
        assert (await client.post(guest + "/messages", json={"menu": 1, "value": "ctx:open"})).status == 403
        assert (await client.get(guest + "/group")).status == 404
    async with browser(tmp_path) as client:
        assert (await send(client, guest, "/pebble"))["messages"][0]["text"] == "Больно."
        for cmd in ("/ask", "/muse", "/liza", "/poem"):
            turn = await send(client, guest, cmd)
            assert not turn["messages"] and not turn["steps"]
        hint = (await send(client, guest, "/unknown"))["messages"][0]["text"]
        assert "/pebble" in hint and "/ask" not in hint


@pytest.fixture
def model(monkeypatch):
    # Виртуальная неделя начинается в будний день.
    from bot.devweb import simulation
    start = datetime(2026, 12, 25, 12, tzinfo=MOSCOW).timestamp()
    monkeypatch.setattr(simulation, "time", SimpleNamespace(time=lambda: start))

    async def complete(**kwargs):
        system = kwargs["messages"][0]["content"]
        payload = {"text": "Я запомнила этот вечер.", "mood": "каприз"}
        if "Выбери одно преобладающее настроение" in system:
            payload = {"mask": "plain"}
        if "полем choice" in system:
            payload = {"choice": 1}
        return SimpleNamespace(id="stub", choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(payload)))])

    api = AsyncMock(side_effect=complete)
    monkeypatch.setattr(llm._client.chat.completions, "create", api)
    return api


async def act(client, url, action, uid=101, **values):
    state = await (await client.get(url)).json()
    response = await client.post(url, json=dict(action=action, version=state["version"], uid=uid, **values))
    assert response.status == 200, await response.text()
    return await response.json()


async def test_studio_choice_without_posting(tmp_path, model):
    async with browser(tmp_path) as client:
        settings = await (await client.get("/api/settings")).json()
        path = "apples/group-choice.md"
        assert path in settings["shared"]["/send"]
        changed = settings["prompts"][path] + "\nПроверка истории."
        update = await client.put("/api/settings", json={"path": path, "text": changed,
                                                        "revision": settings["revision"]})
        assert update.status == 200
        history = await (await client.get("/api/prompt-history", params={"path": path})).json()
        assert any("Проверка истории" in revision["text"] for revision in history)
        url = await create(client, "group") + "/group"
        await act(client, url, "allow")
        await act(client, url, "admin")
        await act(client, url, "grant")
        empty = await act(client, url, "choose", mode="poem")
        assert "нет доступных" in empty["info"]
        model.assert_not_awaited()
        before = await act(client, url, "say", text="Уехал поезд")
        result = await act(client, url, "choose", mode="question")
        assert "Уехал поезд" in result["info"] and result["messages"] == before["messages"]
        assert result["trace"][0]["label"] == "Выбор адресата"
        assert result["trace"][0]["result"] == {"choice": 1}
        assert "Проверка истории" in result["trace"][0]["system"]
        complete = model.side_effect
        model.side_effect = TimeoutError
        error = await act(client, url, "choose", mode="question")
        assert "недоступна" in error["info"] and error["messages"] == before["messages"]
        model.side_effect = complete
        retry = await act(client, url, "choose", mode="question")
        assert "Уехал поезд" in retry["info"]
        assert "Уехал поезд" not in str(await act(client, url, "revoke"))


async def test_studio_return_without_posting(tmp_path, model):
    async with browser(tmp_path) as client:
        url = await create(client, "group") + "/group"
        for action in ("allow", "admin", "grant"):
            await act(client, url, action)
        before = await act(client, url, "say", text="Уехал поезд")
        await act(client, url, "choose", mode="question")
        author = json.loads(model.await_args.kwargs["messages"][1]["content"])["history"][0]["author"]
        result = await act(client, url, "return")
        assert "Я запомнила" in result["info"]
        assert result["messages"] == before["messages"]
        assert len(result["trace"]) == 2
        for call in model.await_args_list[-2:]:
            messages = call.kwargs["messages"]
            assert "Поле author" in messages[0]["content"]
            assert json.loads(messages[1]["content"])["history"] == [
                {"role": "user", "author": author, "text": "Уехал поезд"}
            ]
        assert "Уехал поезд" in str(result["trace"])
        assert "Уехал поезд" not in str(await act(client, url, "revoke"))
    assert not list(tmp_path.rglob("admin-*.sqlite3"))


async def test_group_invite_consent_and_history(tmp_path, model):
    async with browser(tmp_path) as client:
        chat = await create(client, "group")
        url = chat + "/group"
        assert (await client.post(chat + "/messages", json={"text": "/ask"})).status == 409
        assert (await act(client, url, "deny"))["stage"] == "left"
        pending = await act(client, url, "invite")
        assert pending["stage"] == "pending"
        state = await act(client, url, "allow")
        assert (await client.post(url, json=dict(action="deny", version=pending["version"]))).status == 400
        assert len(state["messages"]) == 1
        parent = state["messages"][0]["id"]
        await act(client, url, "later")
        state = await act(client, url, "say", text="Не сохранять", parent=parent)
        assert "Не сохранять" not in str(state)
        model.assert_not_awaited()
        await act(client, url, "grant")
        state = await act(client, url, "say", text="Ложечка", parent=parent)
        assert len(state["messages"]) == 3, state["info"]
        assert state["messages"][-1]["parent"] == state["messages"][1]["id"]
        assert len(state["trace"]) == 2 and "Ложечка" in str(state["trace"])
        assert (await act(client, url, "revoke"))["trace"] == []
        assert "Ложечка" not in str(await act(client, url, "grant"))
    async with browser(tmp_path) as client:
        state = await (await client.get(url)).json()
        assert state["participants"][0]["allowed"] and "Ложечка" not in str(state)
        assert (await client.delete(chat, json={})).status == 200
        assert not list(tmp_path.rglob("*.key"))
        assert not list(tmp_path.rglob("*.bin"))


@pytest.mark.parametrize("direct", [True, False])
async def test_notice_is_private_in_studio(tmp_path, model, direct):
    async with browser(tmp_path) as client:
        url = await create(client, "group") + "/group"
        await act(client, url, "allow")
        await act(client, url, "admin")
        question = "Вечер 🐈 @lisa_studio_bot здесь?"
        panel = await act(client, url, "say", text=question)
        assert panel["notice"]["uid"] == 101 and question not in str(panel)
        for path in ("", "?viewer=102"):
            state = await (await client.get(url + path)).json()
            assert "notice" not in state and question not in str(state)
        model.assert_not_awaited()
        assert "/start g_mine" in panel["notice"]["terms"]
        assert not panel["notice"]["reminder"] and "старуха!" in panel["notice"]["text"]
        if direct:
            state = await act(client, url, "directGrant")
            assert "notice" not in state and state["messages"][-2]["text"] == question
            assert state["messages"][-1]["parent"] == state["messages"][-2]["id"]
            return
        question = "А теперь, @lisa_studio_bot?"
        panel = await act(client, url, "say", text=question)
        assert panel["notice"]["reminder"] and "видеть и помнить" in panel["notice"]["text"]
        assert question not in str(panel)
        model.assert_not_awaited()
        assert "details" not in panel["notice"]
        state = await act(client, url, "grant")
        assert "notice" not in state and state["messages"][-2]["text"] == question
        assert state["messages"][-1]["parent"] == state["messages"][-2]["id"]


async def test_group_time_and_isolation(tmp_path, model, weather_http):
    async with browser(tmp_path) as client:
        other = await create(client, "group") + "/group"
        original = await act(client, other, "allow")
        url = await create(client, "group") + "/group"
        await act(client, url, "allow")
        await act(client, url, "admin")
        for uid in (101, 102):
            await act(client, url, "grant", uid)
        for n in range(12):
            state = await act(client, url, "say", 101 + n % 2, text=f"Слово {n}")
        assert state["burst"]
        await act(client, url, "advance", minutes=15)
        await act(client, url, "sticker", 103)
        state = await act(client, url, "advance", minutes=19)
        assert state["quiet"] == 60
        model.assert_not_awaited()
    async with browser(tmp_path) as client:
        assert (await (await client.get(other)).json()) == original
        state = await act(client, url, "advance", minutes=1)
        assert state["messages"][-1]["label"] == "После разговора"
        assert len(state["messages"]) == 14 and model.await_count == 2
        await act(client, url, "advance", minutes=20)
        assert model.await_count == 2
        state = await act(client, url, "advance", minutes="sunday")
        assert state["messages"][-1]["label"] == "Воскресная запись"
        assert "Слово" not in str(state["trace"])
        weather_http.get.assert_not_called()
        await act(client, url, "member")
        await act(client, url, "advance", minutes="sunday")
        assert model.await_count == 4


async def test_demo_consent_and_demotion_cancel_pending_observation(tmp_path, model):
    async with browser(tmp_path) as client:
        url = await create(client, "group") + "/group"
        await act(client, url, "allow")
        await act(client, url, "admin")
        state = await act(client, url, "grant")
        assert (await client.post(url, json={"action": "sample", "version": state["version"]})).status == 400
        await act(client, url, "grant", 103)
        state = await act(client, url, "sample")
        assert state["burst"] and state["count"] == 12
        assert {r["uid"] for r in state["messages"]} == {0, 101, 103}
        state = await act(client, url, "revoke", 103)
        assert not state["burst"] and state["count"] == 6
        assert all(r["uid"] != 103 for r in state["messages"])
        await act(client, url, "advance", minutes=20)
        await act(client, url, "grant", 102)
        assert (await act(client, url, "sample"))["burst"]
        await act(client, url, "member")
        state = await act(client, url, "advance", minutes=20)
        assert not state["admin"] and not state["count"]
        model.assert_not_awaited()


async def test_group_reply_only_sees_its_branch_and_no_personal_input(tmp_path, model):
    async with browser(tmp_path) as client:
        personal = await create(client, "public")
        await send(client, personal, "/start")
        url = await create(client, "group") + "/group"
        first = (await act(client, url, "allow"))["messages"][0]["id"]
        await act(client, url, "grant")
        await act(client, url, "grant", 102)
        state = await act(client, url, "say", text="Реплика Саши", parent=first)
        branch = state["messages"][-1]["id"]
        await act(client, url, "say", 102, text="Реплика Миши", parent=first)
        state = await act(client, url, "say", text="Продолжение", parent=branch)
        trace = str(state["trace"])
        assert "Реплика Саши" in trace and "Реплика Миши" not in trace
        assert "memories" not in trace and model.await_count == 6
        assert "Реплика Саши" not in str(await act(client, url, "revoke"))


async def test_public_response_has_no_controls_or_shared_history(tmp_path, model):
    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            data = json.dumps({"text": "Я тебя слышу.", "mood": "тихо"})
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=data))])

    regular = model.side_effect

    async def complete(**kwargs):
        return Stream() if kwargs.get("stream") else await regular(**kwargs)

    model.side_effect = complete
    async with browser(tmp_path) as client:
        first = await create(client, "public")
        second = await create(client, "public")
        result = await send(client, first, "Секрет первого чата")
        assert result["messages"][0]["text"] == "Я тебя слышу."
        assert "buttons" not in result["messages"][0]
        other = await send(client, second, "Что я говорил?")
        assert "Секрет первого чата" not in str(other["steps"])
        assert "buttons" not in other["messages"][0]
