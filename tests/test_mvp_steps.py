"""Привязка решений владельца к инциденту и шагам /news и /waiting."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from mvp_harness import dispatcher, press
from test_admin_expansion import rig as rig_fixture
from test_groups import OWNER, user
from test_mvp_telegram import attach
from test_mvp_telegram import dm as admin_update
from test_owner import click, mount, private
from test_preflight_boundaries import drain
from test_preflight_boundaries import separate_vault as separate_vault

from bot import recovery, session_log, userctx
from bot import request_runtime as rr
from bot.services import (
    apples,
    waiting_messages,
)
from bot.services import (
    dialogue_pause as pause,
)

rig = rig_fixture
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("choice", ["current", "expired"])
async def test_late_confirmation(rig, monkeypatch, choice):
    await rr.shutdown()
    attach(rig, monkeypatch)
    dp = dispatcher(rig)
    bad = userctx.root_for(OWNER) / "_request.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    path = pause.folder(rig.bot.id, OWNER)

    def prepare():
        bad.write_text("{")

    def repair():
        bad.write_text(json.dumps({"bots": {str(rig.bot.id): {"seen": [], "latest": {}}}}))

    def incident():
        return json.loads((path / "incident.json").read_text())["id"]

    prepare()
    await dp._process_update(rig.bot, admin_update(401, "/admin"))
    old = rig.sent[-1][0]
    first = incident()
    await dp._process_update(rig.bot, admin_update(402, "/admin"))
    new = rig.sent[-1][0]
    assert old.message_id != new.message_id
    repair()
    await press(rig, dp, new, "Данные сверены", 403)
    assert not pause.paused(rig.bot.id, OWNER)
    prepare()
    await dp._process_update(rig.bot, admin_update(404, "/admin"))
    current = rig.sent[-1][0]
    second = incident()
    assert first != second
    await dp._process_update(rig.bot, admin_update(405, "/pebble"))
    assert (path / "input-405.json").is_file()
    repair()
    await press(rig, dp, old if choice == "expired" else current, "Данные сверены", 406)
    resumed = not pause.paused(rig.bot.id, OWNER)
    handled = sum(m.text == "Я вернулась." for m, _ in rig.sent)
    assert resumed == (choice == "current") and handled == int(choice == "current")


@pytest.mark.parametrize("clicks", ["once", "same", "other"])
async def test_held_user_waiting(rig, monkeypatch, clicks):
    await rr.shutdown()
    attach(rig, monkeypatch)
    entered = asyncio.Event()

    async def block():
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(waiting_messages, "generate_finding", block)
    await dispatcher(rig)._process_update(rig.bot, admin_update(501, "/waiting"))
    await asyncio.wait_for(entered.wait(), 5)
    await rr.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    dp = dispatcher(rig)
    rig.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    first = rig.sent[-1][0]
    path = userctx.root_for(OWNER) / "_request.json"
    saved = path.read_text() if path.exists() else '{"bots":{}}'
    path.write_text("{")
    await dp._process_update(rig.bot, admin_update(511, "/admin"))
    panel = rig.sent[-1][0]
    path.write_text(saved)
    await press(rig, dp, panel, "Данные сверены", 512)
    assert not pause.paused(rig.bot.id, OWNER)
    second = next(m for m, _ in reversed(rig.sent) if "Остался запрос /waiting" in m.text)
    assert first.message_id != second.message_id
    entered.clear()
    release = asyncio.Event()

    async def finish():
        entered.set()
        await release.wait()
        return SimpleNamespace(terminal_text=lambda: "Тестовый ответ")

    model = AsyncMock(side_effect=finish)
    monkeypatch.setattr(waiting_messages, "generate_finding", model)
    await press(rig, dp, second, "Продолжить", 513)
    await asyncio.wait_for(entered.wait(), 5)
    if clicks != "once":
        await press(rig, dp, first if clicks == "other" else second, "Продолжить", 514)
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*list(rr._background))
    sends = sum(m.text == "Тестовый ответ" for m, _ in rig.sent)
    assert model.await_count == sends == 1


@pytest.mark.parametrize("when", ["alone", "busy", "finished"])
async def test_war_race(rig, monkeypatch, when):
    from test_mvp_telegram import events

    from bot.owner.war import pending_input

    await rr.shutdown()
    attach(rig, monkeypatch)
    await private(rig, "/news")
    await click(rig, "Прислать свою")
    mount(rig)
    attach(rig, monkeypatch)
    msgs = [admin_update(810, "Разобрать")]
    if when != "alone":
        msgs.append(admin_update(811, "Второй текст"))
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def answer(mode, text, **kw):
        seen.append(text)
        if len(seen) == 1:
            entered.set()
            await release.wait()
        return {"mask": "plain", "text": "Ответ"}

    monkeypatch.setattr(apples, "generate", answer)
    rig.bot.get_updates = AsyncMock(side_effect=[msgs, []])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    panel = next(m for m, _ in reversed(rig.sent) if "Куда отнести" in m.text)
    assert pending_input(rig.bot.id, OWNER)["material"]
    if when != "alone":
        await asyncio.wait_for(entered.wait(), 4)
    if when == "finished":
        release.set()
        await drain()
    try:
        await asyncio.wait_for(press(rig, dispatcher(rig), panel, "Для разговора", 812), 3)
    finally:
        release.set()
        await drain()
    texts = [e["text"] for e in events() if e["role"] == "user"]
    saved = bool(pending_input(rig.bot.id, OWNER))
    await rr.shutdown()
    assert texts.count("Разобрать") == 1 and not saved and seen.count("Разобрать") == 1


@pytest.mark.parametrize("fault", ["none", "before", "after"])
async def test_war_handoff(rig, monkeypatch, fault):
    from test_mvp_telegram import events

    from bot.errors import VaultError
    from bot.owner.war import pending_input

    await rr.shutdown()
    attach(rig, monkeypatch)
    await private(rig, "/news")
    await click(rig, "Прислать свою")
    mount(rig)
    attach(rig, monkeypatch)
    rig.bot.get_updates = AsyncMock(side_effect=[[admin_update(821, "Сохранить меня")], []])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    panel = next(m for m, _ in reversed(rig.sent) if "Куда отнести" in m.text)
    assert pending_input(rig.bot.id, OWNER)["material"]
    orig = session_log.append_required
    hits = []

    def write(**kw):
        if kw.get("role") == "user" and fault != "none" and not hits:
            hits.append(1)
            if fault == "after":
                orig(**kw)
            raise VaultError("storage")
        return orig(**kw)

    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"mask": "plain", "text": "OK"}))
    monkeypatch.setattr(session_log, "append_required", write)
    failure = None
    try:
        await press(rig, dispatcher(rig), panel, "Для разговора", 822)
        await drain()
    except VaultError as exc:
        failure = type(exc).__name__
    monkeypatch.setattr(session_log, "append_required", orig)
    assert bool(hits) == (fault != "none")
    await rr.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    from bot.services import private_reply

    with userctx.user_scope(OWNER):
        pause.restore_owner(rig.bot, OWNER)
    btn = next(
        b for row in panel.reply_markup.inline_keyboard for b in row if b.text.startswith("Для разговора")
    )
    q = Update.model_validate(
        {
            "update_id": 822,
            "callback_query": {
                "id": "822",
                "from": user(OWNER),
                "chat_instance": "s",
                "message": panel,
                "data": btn.callback_data,
            },
        }
    )
    rig.bot.get_updates = AsyncMock(side_effect=[[q], []])
    assert await recovery.process_offline_backlog(rig.bot, dispatcher(rig))
    with userctx.user_scope(OWNER):
        if not pause.paused(rig.bot.id, OWNER):
            await private_reply.resume_owner(rig.bot)
    await drain()
    texts = [e["text"] for e in events() if e["role"] == "user"]
    saved = bool(pending_input(rig.bot.id, OWNER))
    answers = sum(m.text == "OK" for m, _ in rig.sent)
    await rr.shutdown()
    assert bool(failure) == (fault != "none")
    assert not saved and texts.count("Сохранить меня") == 1 and answers == 1
