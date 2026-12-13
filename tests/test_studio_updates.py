"""Разовый перенос настроек и доступность провайдера без платной генерации."""
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import llm
from bot.devweb.presets import transfer
from bot.devweb.provider import StudioTransport, failure
from bot.devweb.server import create_app
from bot.devweb.settings import Drafts
from bot.voice_config import baseline


def test_initial_voice_version_is_reversible_and_once(tmp_path):
    path = tmp_path / "settings.json"
    drafts = Drafts(path)
    assert drafts.revision == 2
    original = drafts.snapshot(1).edition
    assert original == baseline()
    data = drafts.view()
    assert data["sources"]["solar.maximum"] == "Из промпта"
    assert data["sources"]["common.emoji"] == "Предложено"
    for key, maximum in (("solar", 3), ("lunar", 3), ("observer", 1)):
        mask = drafts.edition.masks[key]
        assert mask.description and mask.speech["maximum"] == maximum
        assert "1–3 предложений" not in mask.text
        assert "Максимум предложений" not in drafts.edition.sections("ask", key)["Речь"]
        assert "Максимум предложений" in drafts.edition.sections("reaction", key)["Речь"]
    assert "потрясающе" not in drafts.edition.masks["solar"].text
    assert not drafts.publication.exists()
    drafts.commit(original.model_dump())
    drafts.db.close()
    restored = Drafts(path)
    assert restored.revision == 3 and restored.edition == original
    restored.db.close()


def test_solar_lunar_remain_concise_without_speech_rules(tmp_path):
    drafts = Drafts(tmp_path / "settings.json")
    for key in ("solar", "lunar"):
        rules = drafts.edition.speech_rules("reaction", key)
        assert (rules["minimum"], rules["maximum"], rules["length"]) == (1, 3, "короткие")
    data = drafts.data
    data["reaction_options"] = dict(base=False, task=False, traits=False, speech=False, examples=False)
    drafts.commit(data)
    for key in ("solar", "lunar"):
        sections = drafts.edition.sections("reaction", key)
        assert "Речь" not in sections
        assert "На дневниковую запись отвечай коротко." in sections["Маска"]
        assert "Максимум предложений" not in drafts.edition.sections("ask", key)["Речь"]
    drafts.db.close()


def test_guide_uses_effective_settings_for_each_task(tmp_path):
    drafts = Drafts(tmp_path / "settings.json")
    data = drafts.data
    data["temperatures"]["ask"] = 0.42
    data["speech"]["maximum"] = 6
    data["masks"]["solar"]["temperature"] = 0
    data["masks"]["observer"]["active"] = False
    drafts.commit(data)
    usage = drafts.view()["maskUsage"]
    assert "observer" not in usage
    assert usage["solar"]["ask"]["temperature"] == 0
    assert usage["lunar"]["ask"]["temperature"] == 0.42
    assert usage["solar"]["reaction"]["speech"]["maximum"] == "mask"
    assert usage["solar"]["ask"]["speech"]["maximum"] == "common"
    assert "minimum" not in usage["solar"]["ask"]["speech"]
    for key, tasks in usage.items():
        for task, params in tasks.items():
            rules = {k: (data["masks"][key] if source == "mask" else data)["speech"][k]
                     for k, source in params["speech"].items()}
            assert rules == drafts.edition.speech_rules(task, key)
    drafts.commit({**data, "speech_enabled": False})
    assert drafts.view()["maskUsage"]["solar"]["reaction"]["speech"] == {}
    drafts.db.close()


def test_transfer_preserves_manual_settings_and_custom_text():
    data = baseline().model_dump()
    mask = data["masks"]["lunar"]
    mask.update(description="Своё описание", text="Другой промпт", speech={"dots": "никогда"})
    data["speech"]["emoji"] = "часто"
    transfer(data)
    assert data["speech"]["emoji"] == "часто"
    assert mask["text"] == "Другой промпт" and mask["description"] == "Своё описание"
    assert mask["speech"] == {"dots": "никогда"}


@pytest.mark.asyncio
async def test_provider_catalog_needs_login_and_no_generation(tmp_path, monkeypatch):
    client = SimpleNamespace(models=SimpleNamespace(list=AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(id="example")]))))
    monkeypatch.setattr(llm, "_client", client)
    async with TestClient(TestServer(create_app("test", tmp_path / "settings.json"))) as web:
        assert (await web.get("/api/provider")).status == 401
        client.models.list.assert_not_called()
        await web.post("/api/login", json={"key": "test"})
        state = await (await web.get("/api/provider")).json()
        assert state["ok"] and state["models"] == ["example"]
        for name in ["guide.css", "guide.js", "articles.js", "help.js", "parameters.js"]:
            assert (await web.get("/" + name)).status == 200


@pytest.mark.asyncio
async def test_alternate_address_keeps_host_and_tls_and_never_retries_read(monkeypatch):
    import asyncio

    loop = asyncio.get_running_loop()
    addresses = [(None, None, None, "", (ip, 443)) for ip in ["192.0.2.1", "192.0.2.2"]]
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=addresses))
    send = AsyncMock(side_effect=[httpx.ConnectTimeout("timeout"), httpx.Response(200), httpx.ReadTimeout("timeout")])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=StudioTransport()) as client:
        result = await client.get("https://api.aitunnel.ru/v1/models")
        assert result.status_code == 200
        with pytest.raises(httpx.ReadTimeout):
            await client.post("https://api.aitunnel.ru/v1/chat/completions", json={})
    requests = [call.args[0] for call in send.await_args_list]
    assert [r.url.host for r in requests] == ["192.0.2.1", "192.0.2.2", "192.0.2.2"]
    assert all(r.headers["Host"] == r.extensions["sni_hostname"] == "api.aitunnel.ru" for r in requests)


def test_failure_categories_do_not_include_raw_response():
    for status, category in [(401, "auth"), (402, "balance"), (404, "model"), (429, "rate"), (503, "outage")]:
        error = Exception("секрет")
        error.status_code = status
        code, text = failure(error)
        assert category == code and "секрет" not in text
    assert failure(socket.gaierror())[0] == "dns"
