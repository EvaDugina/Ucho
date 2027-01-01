"""Границы серии за обслуживание при смене /war. Транспорт и модель локальные."""
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import flush
from test_admin_expansion import rig as admin_rig
from test_groups import user
from test_lisa_mode import switch
from test_owner import click, mount, private

from bot import apple_telegram, lisa_mode, session_log, userctx
from bot.owner.compose import Unavailable
from bot.owner.ledger import office
from bot.services import apples

rig = admin_rig
pytestmark = pytest.mark.asyncio


def restart(rig):
    rig.start()
    mount(rig)
    rig.service = office(rig.bot)
    rig.book = rig.service.book


async def submit(rig, text, parent=None):
    if parent is None:
        with userctx.user_scope(35):
            msg = await rig.text(text, uid=35, chat=35)
            await apple_telegram.react(msg.as_(rig.bot))
    else:
        await rig.text(text, parent=parent)
    await flush(rig)


def record_voice(monkeypatch):
    calls = []

    async def generate(mode, *, returning, context, text=None, **kwargs):
        words = text.splitlines() if text else [row["text"] for row in context["history"]]
        calls.append((returning, lisa_mode.current(), words))
        return {"text": "Вернулась", "mask": "plain"}

    monkeypatch.setattr(apples, "generate", generate)
    return calls


@pytest.mark.parametrize("kind", ["dm", "group"])
@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("mixed", [True, False])
async def test_return_survives_two_restarts(rig, monkeypatch, kind, initial, mixed):
    parent = None
    if kind == "group":
        parent = await rig.active()
        await rig.agree()
    chat = rig.room.chat if parent else None
    if initial:
        await switch(rig, True, chat)
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Первая", parent)
    await switch(rig, not initial, chat)
    menu = await private(rig, "/war")
    if parent:
        menu = await click(rig, "Беседа · Группа")
    assert lisa_mode.label(not initial) in menu.text
    restart(rig)
    if mixed:
        await submit(rig, "Вторая", parent)
    await rig.service.toggle("maintenance", False)
    restart(rig)
    calls = record_voice(monkeypatch)
    await flush(rig)
    restart(rig)
    await flush(rig)
    words = ["Первая", "Вторая"] if mixed else ["Первая"]
    assert calls == [(kind, not initial, words)]
    assert [m.chat.id for m, _ in rig.findings] == ([] if parent else [35])
    assert sum(m.text == "Вернулась" for m, _ in rig.sent) == 1
    assert lisa_mode.state(chat)[0] is not initial
    if parent:
        rows = [row for row in rig.rows() if row["kind"] in {"away_direct", "return"}]
        assert [row["text"] for row in rows] == words + ["Вернулась"]
        assert [row.get("wartime", False) for row in rows] == [initial] + [not initial] * len(words)
    else:
        with userctx.user_scope(35):
            rows = list(session_log.iter_events())
        assert sorted(row["text"] for row in rows) == sorted(words + ["Вернулась"])
        for row in rows:
            assert row["metadata"].get("wartime", False) == (initial if row["text"] == "Первая" else not initial)


@pytest.mark.parametrize("initial", [True, False])
async def test_merge_before_dispatch_uses_current_mode(rig, monkeypatch, initial):
    if initial:
        await switch(rig, True)
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Синий")
    await rig.service.toggle("maintenance", False)
    await switch(rig, not initial)
    restart(rig)
    calls = record_voice(monkeypatch)
    await submit(rig, "Зелёный")
    assert calls == [("dm", not initial, ["Синий", "Зелёный"])]
    assert not rig.service.uncertain()
    with userctx.user_scope(35):
        rows = list(session_log.iter_events())
    assert len(rows) == 3
    for row in rows:
        assert row["metadata"].get("wartime", False) == (initial if row["text"] == "Синий" else not initial)


async def test_switch_does_not_restore_revoked_group_input(rig, monkeypatch):
    parent = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Изъять", parent)
    await switch(rig, True, rig.room.chat)
    rig.store.revoke(rig.room, 2)
    await rig.agree()
    await submit(rig, "Оставить", parent)
    await rig.service.toggle("maintenance", False)
    restart(rig)
    calls = record_voice(monkeypatch)
    await flush(rig)
    assert calls == [("group", True, ["Оставить"])]


async def test_live_input_ignores_old_reserve_mode_but_preserves_imported_mode(rig):
    from aiogram.types import User

    await rig.active()
    await rig.agree()
    await switch(rig, True, rig.room.chat)
    for i, sender in enumerate([User.model_validate(user(2)), None]):
        rig.store.append(rig.room, uid=2, at=rig.now, ids=[1000 + i], text=str(i),
                         kind="away_direct", maintenance=1, wartime=False, sender=sender)
    rig.store.save(rig.room)
    assert [row.get("wartime", False) for row in rig.rows()[-2:]] == [True, False]


async def test_legacy_rows_differing_modes_are_not_discarded(rig, monkeypatch):
    await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    for index, wartime in enumerate([False, True]):
        rig.store.append(rig.room, uid=2, at=rig.now, ids=[1000 + index], text=str(index),
                         kind="away_direct", maintenance=rig.book.epoch, wartime=wartime)
        if index == 0:
            # Как в groups.router, предыдущий вход сохранён. Обрыв на втором до save.
            rig.store.save(rig.room)
    with rig.book.db() as db:
        db.execute("DELETE FROM settings WHERE name='maintenance_wartime'")
    restart(rig)
    await flush(rig)
    await rig.service.toggle("maintenance", False)
    calls = record_voice(monkeypatch)
    await flush(rig)
    assert calls == [("group", False, ["0", "1"])]


@pytest.mark.parametrize("manual", [False, True])
async def test_interrupted_return_keeps_mode_but_manual_retry_uses_current(rig, monkeypatch, manual):
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Первое письмо")
    await rig.service.toggle("maintenance", False)
    with rig.book.db() as db:
        key = db.execute("SELECT key FROM queue WHERE kind='dm' AND state='waiting'").fetchone()[0]
    away = rig.service.away
    assert away.state(key, "waiting", "preparing")
    assert away.return_mode(key) is False
    await switch(rig, True)
    if manual:
        assert away.state(key, "preparing", "failed")
        assert away.state(key, "failed", "waiting")
    restart(rig)
    calls = record_voice(monkeypatch)
    await flush(rig)
    assert calls == [("dm", manual, ["Первое письмо"])]


async def test_switch_while_model_is_running(rig, monkeypatch):
    parent = await rig.active()
    await rig.agree()
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Обращение", parent)

    async def switch_in_flight(*args, **kwargs):
        assert not lisa_mode.current()
        assert lisa_mode.change(True, 0, rig.room.chat)
        assert not lisa_mode.current()
        return {"text": "Ответ", "mask": "plain"}

    generate = AsyncMock(side_effect=switch_in_flight)
    monkeypatch.setattr(apples, "generate", generate)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert lisa_mode.state(rig.room.chat)[0] and not lisa_mode.current()
    assert rig.rows()[-1]["text"] == "Ответ" and not rig.rows()[-1].get("wartime")
    generate.assert_awaited_once()


@pytest.mark.parametrize("kind", ["dm", "group"])
async def test_next_break_cannot_skip_the_previous_queue(rig, monkeypatch, kind):
    parent = None
    if kind == "group":
        parent = await rig.active()
        await rig.agree()
    calls = record_voice(monkeypatch)
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Первый", parent)
    await switch(rig, True, rig.room.chat if parent else None)
    await rig.service.toggle("maintenance", False)
    await private(rig, "/admin")
    await click(rig, "⚙️ Система")
    result = await click(rig, "🛠 Начать обслуживание")
    assert "прошлый перерыв" in result.text
    assert not rig.book.epoch
    restart(rig)
    await flush(rig)
    await rig.service.toggle("maintenance", True)
    await submit(rig, "Второй", parent)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert calls == [(kind, True, ["Первый"]), (kind, True, ["Второй"])]


async def test_next_break_during_generation_and_after_failure(rig, monkeypatch):
    await rig.service.toggle("maintenance", True)
    await submit(rig, "В очередь")
    await rig.service.toggle("maintenance", False)

    async def fail_generation(*args, **kwargs):
        with pytest.raises(Unavailable, match="прошлый перерыв"):
            await rig.service.toggle("maintenance", True)
        raise TimeoutError

    monkeypatch.setattr(apples, "generate", fail_generation)
    await flush(rig)
    assert not rig.book.epoch
    incident, = rig.service.uncertain()
    assert incident["state"] == "failed"
    await rig.service.toggle("maintenance", True)
    assert [r["key"] for r in rig.service.uncertain()] == [incident["key"]]
