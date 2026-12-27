"""Локальная студия. Вместо внешней модели — предопределённые ответы."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import llm
from bot.devweb.apples import create_app
from bot.devweb.settings import DEFAULT_MODEL
from bot.services import garden_time
from bot.services.apples import ANOTHER


@pytest.mark.asyncio
async def test_start_conversation_memory_restart_and_isolation(tmp_path, monkeypatch):
    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            data = {"mood": "радость", "text": "Я скучала. А ты?"}
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=json.dumps(data)))])

    async def respond(**kwargs):
        data = json.loads(kwargs["messages"][1]["content"])
        if kwargs.get("stream"):
            return Stream()
        answer = {"mask": "faith"}
        if isinstance(data, list):
            assert len(data) == 1 and data[0]["assistant"].endswith("?")
            answer = {"items": [{"kind": "fact", "turn": 0, "topic": "имя", "detail": "Саша", "keywords": ["зовут"]}] if data[0]["user"] == "Саша" else []}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(answer)))])

    model = AsyncMock(side_effect=respond)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)

    async def send(chat, text):
        url = "/api/chats/" + chat["id"]
        response = await client.post(url + "/messages", json={"text": text, "model": DEFAULT_MODEL})
        assert response.status == 202
        number = (await response.json())["turn"]
        async with client.get(url + "/events", read_bufsize=2**20) as stream, asyncio.timeout(6):
            async for line in stream.content:
                if line.startswith(b"data: "):
                    event = json.loads(line[6:])
                    turn = event["turns"][-1] if "turns" in event else event
                    if turn.get("id") == number and turn.get("status") == "готово":
                        return turn

    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        chat = await (await client.post("/api/chats", json={})).json()
        welcome = await send(chat, "/start")
        assert len(welcome["messages"]) == 2 and not welcome["steps"]
        first = await send(chat, "Саша")
        assert json.loads(first["steps"][1]["input"][0]["content"])["history"][0]["text"] == welcome["messages"][1]["text"]
        for text in ("Как ты?", "А я по тебе!", "До встречи"):
            turn = await send(chat, text)
        assert [s["task"] for s in turn["steps"]] == ["lisa_memory", "lisa_choose", "reaction"]
        assert turn["messages"][-1]["text"] == "Я скучала. А ты?"
        assert turn["mood"] == "радость" and model.await_count == 11
        assert turn["steps"][0]["result"] == {"items": []}
        assert turn["answerContext"]["data"]["memories"][0]["detail"] == "Саша"

    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        await client.get("/api/catalog")
        again = await send(chat, "Как меня зовут?")
        payload = json.loads(again["steps"][1]["input"][0]["content"])
        assert payload["memories"][0]["detail"] == "Саша"
        assert payload["history"][-2]["text"] == "До встречи"
        assert len(again["steps"]) == 3
        second = await (await client.post("/api/chats", json={})).json()
        fresh = await send(second, "Как меня зовут?")
        assert set(json.loads(fresh["steps"][1]["input"][0]["content"])) == {
            "message", "day_part", "time", "circumstances",
        }

        # Сравнение воспроизводит ровно снимок выбранного хода, включая давний факт.
        response = await client.post("/api/jobs", json={
            "source": {"chat": chat["id"], "turn": again["id"]},
            "variants": [{"mask": "apples", "model": DEFAULT_MODEL, "temperature": t} for t in (.3, .8)],
        })
        assert response.status == 202
        url = "/api/jobs/" + (await response.json())["id"]
        async with client.get(url + "/events", read_bufsize=2**20) as stream, asyncio.timeout(6):
            async for line in stream.content:
                if line.startswith(b"data: "):
                    job = json.loads(line[6:])
        assert job["status"] == "готово"
        for variant in job["variants"]:
            assert json.loads(variant["steps"][-1]["input"][0]["content"]) == payload
        assert (await client.post(url, json={"action": "vote", "winner": 0})).status == 200
        child = await (await client.post(url, json={"action": "fork"})).json()
        continued = await send(child, "Пойдём гулять?")
        copied = json.loads(continued["steps"][1]["input"][0]["content"])
        assert copied["memories"] == payload["memories"]
        assert copied["history"][-2:] == [{"role": "user", "text": "Как меня зовут?"},
                                          {"role": "assistant", "text": job["variants"][0]["answer"]}]


@pytest.mark.asyncio
async def test_variants_after_restart_and_failed_entry(tmp_path, monkeypatch, weather_http):
    monkeypatch.setattr(garden_time, "current", lambda: "вечер")
    replies = iter([
        {"mask": "shade"}, {"mood": "сомнение", "text": "Нет, всё же лиловое."},
        {"mask": "faith"}, {}, {}, {"mood": "надежда", "text": "Молилась."},
        {}, {}, {"mood": "озорство", "text": "Я такая свинья!"},
    ])

    async def respond(**kwargs):
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(next(replies))))
        return SimpleNamespace(choices=[choice], id="offline")

    model = AsyncMock(side_effect=respond)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)

    async def send(client, data):
        response = await client.post(url+"/messages", json=data)
        assert response.status == 202
        number = (await response.json())["turn"]
        async with client.get(url+"/events", read_bufsize=2**20) as stream:
            async with asyncio.timeout(5):
                async for line in stream.content:
                    if line.startswith(b"data: "):
                        event = json.loads(line[6:])
                        turn = event["turns"][-1] if "turns" in event else event
                        if turn.get("id") == number and (turn.get("retryable") or turn.get("status") == "готово"):
                            return turn

    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        menu = await send(client, {"text": "/liza"})
        mid = menu["messages"][0]["id"]
        assert not menu["steps"]
        for key in ("weather", "time", "place", "circumstances", "dreams"):
            buttons = menu["messages"][0]["buttons"]
            value = next(b["value"] for b in buttons if b["value"].startswith(f"ctx:{key}:"))
            changed = await send(client, {"menu": mid, "value": value})
            assert changed["id"] == menu["id"] and not changed["steps"]
            assert (await client.post(url+"/messages", json={"menu": mid, "value": value})).status == 409
            menu = changed
        assert not model.await_count and not weather_http.get.called
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        first = await send(client, {"menu": mid, "value": menu["messages"][0]["buttons"][-1]["value"]})
        mid = first["messages"][-1]["id"]
        assert first["disposition"] == "shade" and first["dispositionName"] == "Наваждение"
        assert "свет, оттенок, точность" in first["steps"][0]["system"]
        assert "свет, оттенок, точность" not in first["steps"][1]["system"]
    monkeypatch.setattr(garden_time, "current", lambda: "ночь")
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        failed = await send(client, {"menu": mid, "value": ANOTHER})
        assert failed["retryable"] and failed["disposition"] == "faith"
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        final = await send(client, {"retry": failed["id"]})
        assert final["messages"][-1]["text"] == "Молилась."
        assert final["disposition"] == "faith" and model.await_count == 6
        assert final["dispositionName"] == "Вера" and final["mood"] == "надежда"
        assert "## Вера\n" in final["steps"][0]["system"]
        assert (await client.post(url+"/messages", json={"menu": mid, "value": ANOTHER})).status == 409
        message = final["messages"][-1]
        button = next(b for b in message["buttons"] if b["label"] == "Озорство")
        choice = {"menu": message["id"], "value": button["value"]}
        failed = await send(client, choice)
        assert failed["retryable"] and failed["disposition"] == "mischief" and model.await_count == 8
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        manual = await send(client, {"retry": failed["id"]})
        assert manual["variant"] and manual["manualDisposition"] and manual["input"] == "/liza"
        assert manual["disposition"] == "mischief" and manual["messages"][-1]["text"] == "Я такая свинья!"
        assert len(manual["steps"]) == 1 and model.await_count == 9
        for call in model.await_args_list:
            assert json.loads(call.kwargs["messages"][1]["content"]) == {}
        assert (await client.post(url+"/messages", json=choice)).status == 409
        assert (await client.post("/api/logout", json={})).status == 200


@pytest.mark.asyncio
async def test_context_retry_after_weather_failure_and_restart(tmp_path, monkeypatch, weather_http):
    replies = iter([{"mask": "faith"}, {}, {}, {"mood": "надежда", "text": "Молилась."}])

    async def respond(**kwargs):
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(next(replies))))
        return SimpleNamespace(choices=[choice], id="offline")

    model = AsyncMock(side_effect=respond)
    monkeypatch.setattr(llm._client.chat.completions, "create", model)

    async def send(data):
        response = await client.post(url+"/messages", json=data)
        assert response.status == 202
        async with client.get(url+"/events", read_bufsize=2**20) as stream:
            async with asyncio.timeout(5):
                async for line in stream.content:
                    if line.startswith(b"data: "):
                        event = json.loads(line[6:])
                        turn = event["turns"][-1] if "turns" in event else event
                        if turn.get("retryable") or turn.get("status") == "готово":
                            return turn

    weather_http.response.status = 503
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        chat = await (await client.post("/api/chats", json={})).json()
        url = "/api/chats/" + chat["id"]
        menu = await send({"text": "/liza"})
        selection = {"menu": menu["messages"][0]["id"], "value": menu["messages"][0]["buttons"][-1]["value"]}
        failed = await send(selection)
        assert failed["retryable"] and set(failed["context"]) == {
            "day_part", "time", "place", "circumstances", "dreams",
        }
    weather_http.response.status = 200
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        assert (await client.post(url+"/messages", json=selection)).status == 409
        final = await send({"retry": failed["id"]})
        assert final["status"] == "готово" and final["disposition"] == "faith"
        assert final["context"] == failed["context"] and len(final["steps"]) == 1
        assert weather_http.get.call_count == 1 and model.await_count == 4
