"""Локальная студия. Вместо внешней модели — предопределённые ответы."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import llm
from bot.devweb.apples import create_app
from bot.services import garden_time
from bot.services.apples import ANOTHER


@pytest.mark.asyncio
async def test_variants_after_restart_and_failed_entry(tmp_path, monkeypatch):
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
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        first = await send(client, {"menu": mid, "value": "liza:none"})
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
        assert manual["variant"] and manual["manualDisposition"] and manual["input"] == "Без контекста"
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
        selection = {"menu": menu["messages"][0]["id"], "value": "liza:all"}
        failed = await send(selection)
        assert failed["retryable"] and set(failed["context"]) == {"day_part", "time", "place"}
    weather_http.response.status = 200
    async with TestClient(TestServer(create_app("local", tmp_path))) as client:
        await client.post("/api/login", json={"key": "local"})
        assert (await client.post(url+"/messages", json=selection)).status == 409
        final = await send({"retry": failed["id"]})
        assert final["status"] == "готово" and final["disposition"] == "faith"
        assert final["context"] == failed["context"] and len(final["steps"]) == 1
        assert weather_http.get.call_count == 1 and model.await_count == 4
