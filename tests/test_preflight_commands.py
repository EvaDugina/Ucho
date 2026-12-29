"""Остановка между приёмом материала и готовой репликой."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import rig as rig_fixture
from test_groups import OWNER
from test_mvp_telegram import attach, dm
from test_owner import click, mount, private
from test_war import TEXT

from bot import recovery, request_runtime, session_log, userctx
from bot.intake import DurableDispatcher
from bot.owner.war import pending_input
from bot.services import war_news

rig = rig_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [True, False])
async def test_interrupt_after_material(rig, monkeypatch, draft):
    await request_runtime.shutdown()
    attach(rig, monkeypatch)
    if draft:
        await rig.active()
        await private(rig, "/send")
        await click(rig, "Группа")
        await click(rig, "Новости")
    else:
        await private(rig, "/news")
    await click(rig, "Прислать свою")
    started = asyncio.Event()

    async def reading(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(war_news, "manual", reading)
    ingress = DurableDispatcher()
    ingress.feed_update = rig.dp.feed_update
    n = len(rig.sent)
    assert await ingress._process_update(rig.bot, dm(888, TEXT))
    await asyncio.wait_for(started.wait(), 5)
    await request_runtime.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    rig.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    with userctx.user_scope(OWNER):
        raw = [r for r in session_log.iter_events() if r["kind"] == "war"]
    # Команда и свой материал могут попасть в разные файлы в одну секунду.
    assert sorted(r["text"] for r in raw) == ([TEXT] if draft else ["/news", TEXT])
    step = pending_input(rig.bot.id, OWNER)
    print(
        "WAR rows",
        len(raw),
        "pending",
        bool(step),
        "new replies",
        len(rig.sent) - n,
        "tasks",
        len(request_runtime._background),
    )
    assert step and step["step"] == "started" and bool(step["target"]) == draft
    assert len(rig.sent) > n and not request_runtime._background
    monkeypatch.setattr(war_news, "manual", AsyncMock(side_effect=war_news.Unreadable))
    await click(rig, "Продолжить")
    assert not pending_input(rig.bot.id, OWNER)
    with userctx.user_scope(OWNER):
        assert [r for r in session_log.iter_events() if r["kind"] == "war"] == raw
    war_news.manual.assert_awaited_once()


@pytest.mark.asyncio
async def test_pause_notice_failure_does_not_release_chat(rig, monkeypatch):
    from bot.owner.ledger import office
    from bot.services import dialogue_pause

    service = office(rig.bot)
    uid = OWNER + 100
    dialogue_pause.hold(rig.bot, uid)
    with service.book.db() as db:
        row = db.execute("SELECT * FROM queue WHERE key LIKE 'pause:%'").fetchone()
        db.execute("UPDATE queue SET state='preparing' WHERE key=?", (row["key"],))
    post = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(service.ui, "post", post)
    await service.deliver(row)
    dialogue_pause.hold(rig.bot, uid)
    with service.book.db() as db:
        rows = db.execute("SELECT state FROM queue WHERE key LIKE 'pause:%'").fetchall()
        assert [r["state"] for r in rows] == ["unknown"]
    post.assert_awaited_once()
    assert dialogue_pause.paused(rig.bot.id, uid)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_interrupted_waiting(rig, monkeypatch, retry):
    from types import SimpleNamespace

    from bot.services import waiting_messages

    await request_runtime.shutdown()
    attach(rig, monkeypatch)
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(waiting_messages, "generate_finding", hang)
    ingress = DurableDispatcher()
    ingress.feed_update = rig.dp.feed_update
    assert await ingress._process_update(rig.bot, dm(899, "/waiting"))
    await asyncio.wait_for(started.wait(), 5)
    await request_runtime.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    generate = AsyncMock(return_value=SimpleNamespace(terminal_text=lambda: "Готово"))
    monkeypatch.setattr(waiting_messages, "generate_finding", generate)
    rig.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    generate.assert_not_awaited()
    await click(rig, "Продолжить" if retry else "Отмена")
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    assert generate.await_count == int(retry)
    with userctx.user_scope(OWNER):
        assert [r["role"] for r in session_log.iter_events() if r["kind"] == "waiting"] == (
            ["user", "assistant"] if retry else ["user"]
        )
