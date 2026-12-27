"""Вход в dev-студию с компьютера и по Wi-Fi."""
import sqlite3
from time import monotonic
from unittest.mock import Mock

import pytest
from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer

from bot.devweb import devices
from bot.devweb.devices import COOKIE, OWNER_TTL, PAIR_SECONDS, Devices, wifi_address
from bot.devweb.server import create_app


def test_wifi_is_opt_in_and_restricted():
    assert wifi_address("") == ""
    assert wifi_address("10.0.0.1") == "10.0.0.1:8081"
    for address in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "192.168.1.1:8081", "hostname"):
        with pytest.raises(ValueError):
            wifi_address(address)
    with sqlite3.connect(":memory:") as db, pytest.raises(web.HTTPConflict):
        Devices(db, "key").invite()


def test_invitation_expires_and_limits_attempts(monkeypatch):
    with sqlite3.connect(":memory:") as db:
        dev = Devices(db, "key", wifi_address("192.168.1.5"))
        code = dev.invite()["code"]
        for _ in range(5):
            assert not dev.exchange("wrong")
        assert not dev.exchange(code)
        old, new = dev.invite()["code"], dev.invite()["code"]
        assert not dev.exchange(old)
        later = monotonic() + PAIR_SECONDS
        monkeypatch.setattr(devices, "time", Mock(monotonic=lambda: later))
        assert not dev.exchange(new)


@pytest.mark.asyncio
async def test_desktop_login_survives_restart_until_logout(tmp_path):
    path = tmp_path / "settings.json"
    async with TestClient(TestServer(create_app("key", path))) as desktop:
        login = await desktop.post("/api/login", json={"key": "key"})
        cookie = login.cookies[COOKIE]
        assert cookie["httponly"] and cookie["samesite"] == "Strict"
        assert int(cookie["max-age"]) == OWNER_TTL
        assert (await desktop.post("/api/pair", json={})).status == 409
    async with TestClient(TestServer(create_app("new-key", path))) as desktop:
        headers = {"Cookie": f"{COOKIE}={cookie.value}"}
        assert (await desktop.get("/api/catalog", headers=headers)).status == 200
        assert (await desktop.post("/api/logout", headers=headers, json={})).status == 200
        assert (await desktop.get("/api/catalog", headers=headers)).status == 401
        assert (await desktop.post("/api/login", json={"key": "key"})).status == 401


@pytest.mark.asyncio
async def test_wifi_code_replay_host_spoofing_and_revocation(tmp_path, monkeypatch):
    wifi = wifi_address("192.168.1.5")
    app = create_app("key", tmp_path / "settings.json", wifi=wifi)
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/pair", json={})).status == 401
        await client.post("/api/login", json={"key": "key"})
        invitation = await (await client.post("/api/pair", json={})).json()
        assert invitation["url"] == f"http://{wifi}/"
        assert invitation["png"].startswith("data:image/png;base64,")
        pair = {"pair": invitation["code"]}
        assert (await client.post("/api/login", json=pair)).status == 401
        headers = {"Host": wifi, "Origin": f"http://{wifi}"}
        assert (await client.get("/api/catalog", headers=headers)).status == 403
        # Переключаем роль тестового сокета. Cookie компьютера остаётся у клиента.
        with monkeypatch.context() as patch:
            patch.setattr(devices, "LAN_PORT", client.server.port)
            assert (await client.get("/api/catalog")).status == 403
            assert (await client.get("/api/catalog", headers=headers)).status == 401
            assert (await client.post("/api/login", json={"key": "key"}, headers=headers)).status == 401
            foreign = {**headers, "Origin": "http://localhost"}
            assert (await client.post("/api/login", json=pair, headers=foreign)).status == 403
            login = await client.post("/api/login", json=pair, headers=headers)
            assert login.status == 200
            assert (await client.post("/api/login", json=pair, headers=headers)).status == 401
            phone = {**headers, "Cookie": f"{COOKIE}={login.cookies[COOKIE].value}"}
            assert (await (await client.get("/api/catalog", headers=phone)).json())["mobile"]
            assert (await client.post("/api/pair", json={}, headers=phone)).status == 403
        await client.post("/api/login", json={"key": "key"})
        assert (await client.delete("/api/pair", json={})).status == 200
        monkeypatch.setattr(devices, "LAN_PORT", client.server.port)
        assert (await client.get("/api/catalog", headers=phone)).status == 401


@pytest.mark.asyncio
async def test_paired_devices_only_see_their_own_temporary_public_chat(tmp_path, monkeypatch):
    import asyncio

    from bot import userctx
    from bot.devweb.apples import create_app as lisa
    from bot.devweb.generation import Experiment
    from bot.llm_schema import Completion

    roots = set()
    started, release = asyncio.Event(), asyncio.Event()

    async def generate(active, client, task, messages, temperature):
        assert not active.owner
        roots.add(userctx.user_root())
        active.turn["steps"].append({"system": "Скрытый текст инспектора"})
        if task == "lisa_choose":
            started.set()
            await release.wait()
            return Completion('{"mask":"plain"}', "stub")
        return Completion('{"text":"Привет.","mood":"тихо"}', "stub")

    monkeypatch.setattr(Experiment, "generate", generate)

    wifi = wifi_address("192.168.1.5")
    app = lisa("key", tmp_path, wifi=wifi)
    # Три устройства используют один тестовый порт. Каждое передаёт только свою cookie.
    async with TestClient(TestServer(app), cookie_jar=DummyCookieJar()) as client:
        owner = await client.post("/api/login", json={"key": "key"})
        desktop = {"Cookie": f"{COOKIE}={owner.cookies[COOKIE].value}"}
        original = await (await client.post("/api/chats", json={"mode": "owner"}, headers=desktop)).json()
        cid = original["id"]
        headers = {"Host": wifi, "Origin": f"http://{wifi}"}

        async def connect():
            code = await (await client.post("/api/pair", json={}, headers=desktop)).json()
            with monkeypatch.context() as patch:
                patch.setattr(devices, "LAN_PORT", client.server.port)
                login = await client.post("/api/login", json={"pair": code["code"]}, headers=headers)
                assert login.status == 200
                return {**headers, "Cookie": f"{COOKIE}={login.cookies[COOKIE].value}"}

        first, second = await connect(), await connect()
        with monkeypatch.context() as patch:
            patch.setattr(devices, "LAN_PORT", client.server.port)
            home = await (await client.get("/", headers=first)).text()
            assert "phone.js" in home and "Опубликовать" not in home
            assert (await client.get("/phone.js", headers=first)).status == 200
            assert await (await client.get("/api/catalog", headers=first)).json() == {"mobile": True, "chats": []}
            for path in ("chats", "settings", "publication", "provider", "prompt-history", "library/tests",
                         f"chats/{cid}/events", f"chats/{cid}/group", "jobs/id/events"):
                assert (await client.get("/api/" + path, headers=first)).status == 403
            for path in ("chats", "publication", "jobs", f"chats/{cid}/messages", "pair"):
                assert (await client.post("/api/" + path, headers=first, json={"mode": "owner"})).status == 403
            assert (await client.put("/api/settings", headers=first, json={})).status == 403
            assert (await client.delete(f"/api/chats/{cid}", headers=first, json={})).status == 403
            assert (await client.post("/api/phone", headers=first, json={"text": "/liza"})).status == 403
            assert (await client.post("/api/phone", headers=first, json={"text": "x", "menu": 3})).status == 400
            result = await client.post("/api/phone", headers=first, json={"text": "/pebble"})
            assert result.status == 200, await result.text()
            async with asyncio.timeout(3):
                while (data := await (await client.get("/api/phone", headers=first)).json())["busy"]:
                    await asyncio.sleep(0.01)
            assert data == {"busy": False, "turns": [{"input": "/pebble", "answers": ["Больно."]}]}
            result = await client.post("/api/phone", headers=first, json={"text": "Здравствуй"})
            assert result.status == 200
            try:
                await asyncio.wait_for(started.wait(), 3)
                view = await (await client.get("/api/phone", headers=first)).json()
                assert view["busy"] and view["waiting"].startswith("C:\\ЛИЗА\\")
                assert "\n> " in view["waiting"] and "инспектора" not in str(view)
                assert "waiting" not in await (await client.get("/api/phone", headers=second)).json()
            finally:
                release.set()
            async with asyncio.timeout(3):
                while (data := await (await client.get("/api/phone", headers=first)).json())["busy"]:
                    await asyncio.sleep(0.01)
            assert data["turns"][-1] == {"input": "Здравствуй", "answers": ["Привет."]}
            assert "waiting" not in data
            assert "инспектора" not in str(data)
            assert len(roots) == 1 and next(iter(roots)).is_dir()
            assert not (await (await client.get("/api/phone", headers=second)).json())["turns"]
            assert (await client.post("/api/logout", headers=first, json={})).status == 200
            assert not next(iter(roots)).exists()
            assert (await client.get("/api/phone", headers=first)).status == 401
            assert (await client.get("/api/phone", headers=second)).status == 200
        assert (await client.get("/api/phone", headers=desktop)).status == 403
        assert [c["id"] for c in await (await client.get("/api/chats", headers=desktop)).json()] == [cid]
