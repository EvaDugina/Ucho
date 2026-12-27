"""Участие в группах при паузе личного чата и ошибках доставки."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import Update
from mvp_harness import dispatcher, press_as
from test_admin_expansion import rig as rig_fixture
from test_groups import user
from test_mvp_telegram import attach
from test_mvp_telegram import dm as admin_update
from test_preflight_boundaries import separate_vault as separate_vault

from bot import recovery, userctx
from bot import request_runtime as rr
from bot.services import (
    dialogue_pause as pause,
)

rig = rig_fixture
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("state", ["normal", "paused", "broken"])
@pytest.mark.parametrize("offline", [False, True])
async def test_revoke_during_pause(rig, monkeypatch, offline, state):
    from test_groups import CHAT

    await rr.shutdown()
    attach(rig, monkeypatch)
    await rig.active()
    panel = await rig.agree(uid=2)
    await rig.text("До отзыва", uid=2)
    assert "2" in rig.room.grants
    if state == "broken":
        root = userctx.root_for(2)
        root.mkdir(parents=True, exist_ok=True)
        (root / "_request.json").write_text("{")
    if state == "paused":
        pause.hold(rig.bot, 2)
    btn = panel.reply_markup.inline_keyboard[0][0]
    assert btn.callback_data.endswith(":revoke")
    q = Update.model_validate(
        {
            "update_id": rig.n + 1,
            "callback_query": {
                "id": str(rig.n + 1),
                "from": user(2),
                "chat_instance": "g",
                "message": panel,
                "data": btn.callback_data,
            },
        }
    )
    dp = dispatcher(rig)
    if offline:
        rig.runtime.replaying = True
        rig.bot.get_updates = AsyncMock(side_effect=[[q], []])
        assert await recovery.process_offline_backlog(rig.bot, dp)
        rig.runtime.replaying = False
    else:
        assert await dp._process_update(rig.bot, q)
    await rig.drain()
    rig.n += 1
    await rig.text("После отзыва", uid=2)
    remaining = "2" in rig.store.load(CHAT).grants
    saved = any(row.get("text") == "После отзыва" for row in rig.rows())
    assert not remaining and not saved


@pytest.mark.parametrize("when", ["ok", "paused"])
async def test_mine(rig, monkeypatch, when):
    await rr.shutdown()
    attach(rig, monkeypatch)
    await rig.active()
    await rig.agree(uid=2)
    if when == "paused":
        pause.hold(rig.bot, 2)
    prev = len(rig.sent)
    await dispatcher(rig)._process_update(rig.bot, admin_update(980, "/start g_mine", uid=2))
    revoke = any(
        m.chat.id == 2
        and m.reply_markup
        and any(
            b.callback_data and b.callback_data.endswith(":revoke")
            for r in m.reply_markup.inline_keyboard
            for b in r
        )
        for m, _ in rig.sent[prev:]
    )
    assert revoke


@pytest.mark.parametrize("kind", ["normal", "raw_error", "raw_after_write"])
async def test_raw_rollback(rig, monkeypatch, kind):
    from test_groups import CHAT

    first = await rig.active()
    await rig.agree()
    from bot.groups import store

    orig = store._write
    hits = []

    def write(path, data):
        if path.name.endswith(".room.bin") and kind != "normal" and not hits:
            hits.append(1)
            if kind == "raw_after_write":
                orig(path, data)
            raise OSError("raw sync")
        return orig(path, data)

    monkeypatch.setattr(store, "_write", write)
    await rig.text("Один ответ", parent=first)
    monkeypatch.setattr(store, "_write", orig)
    assert bool(hits) == (kind != "normal")
    rig.start()
    rig.now += 300
    await rig.tick()
    sent = [m for m, _ in rig.sent if m.chat.id == CHAT and m.text == "Ответ Лизы"]
    raw = [r for r in rig.rows() if r["kind"] == "reply"]
    assert len(sent) == len(raw) == 1 and not rig.room.replies


@pytest.mark.parametrize("trouble", ["none", "forbidden", "timeout"])
async def test_revoke_notice_unavailable(rig, monkeypatch, trouble):
    from aiogram.exceptions import TelegramForbiddenError
    from test_groups import CHAT

    await rr.shutdown()
    attach(rig, monkeypatch)
    await rig.active()
    panel = await rig.agree(uid=2)
    btn = panel.reply_markup.inline_keyboard[0][0]
    assert btn.callback_data.endswith(":revoke")
    q = Update.model_validate(
        {
            "update_id": rig.n + 1,
            "callback_query": {
                "id": str(rig.n + 1),
                "from": user(2),
                "chat_instance": "g",
                "message": panel,
                "data": btn.callback_data,
            },
        }
    )

    def send(chat_id, text, **kw):
        if chat_id == 2 and trouble == "forbidden":
            raise TelegramForbiddenError(method=SendMessage(chat_id=2, text=text), message="blocked")
        if chat_id == 2 and trouble == "timeout":
            raise TimeoutError
        return rig.send(chat_id, text, **kw)

    rig.bot.send_message.side_effect = send
    rig.runtime.replaying = True
    msgs = [q, admin_update(rig.n + 2, "/pebble", uid=7)]
    rig.bot.get_updates = AsyncMock(side_effect=[msgs, []])
    ok = await recovery.process_offline_backlog(rig.bot, dispatcher(rig))
    remaining = "2" in rig.store.load(CHAT).grants
    neighbour = any(m.chat.id == 7 and m.text == "Я вернулась." for m, _ in rig.sent)
    rig.bot.get_updates = AsyncMock(side_effect=[msgs, []])
    retry = await recovery.process_offline_backlog(rig.bot, dispatcher(rig))
    receipts = sum(m.chat.id == 7 and m.text == "Я вернулась." for m, _ in rig.sent)
    assert retry and receipts == 1
    assert not remaining and neighbour and ok


@pytest.mark.parametrize("state", ["normal", "paused"])
async def test_revoke_inflight(rig, monkeypatch, state):
    from test_groups import CHAT

    await rr.shutdown()
    attach(rig, monkeypatch)
    first = await rig.active()
    panel = await rig.agree(uid=2)
    if state == "paused":
        pause.hold(rig.bot, 2)
    entered, release = asyncio.Event(), asyncio.Event()

    async def generate(*a):
        entered.set()
        await release.wait()
        return "Результат"

    monkeypatch.setattr(rig.runtime, "generate", generate)
    await rig.text("До отзыва", parent=first, uid=2, wait=False)
    await asyncio.wait_for(entered.wait(), 5)
    try:
        await press_as(rig, panel, 2)
    finally:
        release.set()
    await rig.drain()
    sent = sum(m.chat.id == CHAT and m.text == "Результат" for m, _ in rig.sent)
    active = "2" in rig.store.load(CHAT).grants
    assert not active and sent == 0
