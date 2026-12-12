"""Вход в dev-студию с компьютера и по Wi-Fi."""
import sqlite3
from time import monotonic
from unittest.mock import Mock

import pytest
from aiohttp import web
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
