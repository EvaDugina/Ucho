"""Разрешение возврата зависит от реальных журналов и решения получателя."""
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from mvp_harness import call_info
from test_admin_expansion import flush, mount
from test_admin_expansion import rig as admin_rig
from test_apples import CHOSEN, REACTION
from test_apples import tg as telegram
from test_lisa_thought import THOUGHT
from test_mvp_incidents import startup
from test_owner import click, private
from test_preflight_boundaries import delivery_tap

from bot import main, request_runtime, session, session_log, userctx, users
from bot.groups.store import Store
from bot.owner.compose import Unavailable
from bot.owner.ledger import office
from bot.owner.service import Service
from bot.owner.ui import Panels
from bot.repositories import request_state
from bot.services import apples, private_delivery
from bot.services.session_messages import split_for_telegram
from deploy.check_rollback import check, select

rig = admin_rig
tg = telegram
pytestmark = pytest.mark.asyncio


async def test_maintenance_precedes_backlog(tg, monkeypatch, tmp_path):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(session, "VAULT_PATH", tmp_path / "vault")
    polling = startup(tg, monkeypatch)
    seen = []

    async def offline(**kwargs):
        service = office(tg.bot)
        seen.append((service.emergency, service.book.epoch))
        return []

    tg.bot.get_updates = AsyncMock(side_effect=offline)
    await main.run_bot(tg.bot, reserve=True)
    assert seen == [(True, office(tg.bot).book.epoch)] and seen[0][1]
    polling.assert_awaited_once()


async def write_letter(tg, stub_completion, monkeypatch, action="resend"):
    monkeypatch.setattr(users, "is_allowed", lambda uid: False)
    text = "Начало " * 620 + "Последняя часть"
    first, last = split_for_telegram(text, as_html=True)
    stub_completion(AsyncMock(return_value={"items": []}))
    result = {"text": "Следующее письмо", "mask": "plain"}
    monkeypatch.setattr(apples, "generate", AsyncMock(side_effect=[dict(result, text=text), result, result]))

    async def lose_last(bot, method, **kw):
        if isinstance(method, SendMessage) and method.text == last:
            raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = lose_last
    await tg.feed("Длинное письмо")
    tg.bot.session.side_effect = tg.transport
    assert call_info(tg) == [first, private_delivery.MORE]
    tap = delivery_tap(tg, 2450, action)
    await tg.feed("Другая тема")
    await tg.feed("Ещё одна")
    await request_runtime.shutdown()
    return tap.callback_query, last


async def write_thought(tg, stub_completion):
    stub_completion(AsyncMock(side_effect=[CHOSEN, THOUGHT]))
    await tg.feed("/muse")
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls))
    await request_runtime.shutdown()
    assert tg.calls[-1].text == THOUGHT["text"]


@pytest.mark.parametrize("scenario", ["normal", "thought", "resend", "received", "decline"])
async def test_rollback_after_write(tg, stub_completion, monkeypatch, tmp_path, scenario):
    root = tmp_path / "vault"
    monkeypatch.setattr(userctx, "VAULT_PATH", root)
    monkeypatch.setattr(session, "VAULT_PATH", root)
    if scenario == "normal":
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
        await tg.feed("Я тут")
        await request_runtime.shutdown()
        assert select(root, previous_version="2") == "previous"
        return
    if scenario == "thought":
        await write_thought(tg, stub_completion)
    else:
        query, last = await write_letter(tg, stub_completion, monkeypatch, scenario)
    assert select(root, previous_version="2") == "reserve"
    with pytest.raises(ValueError, match="incompatible"):
        check(root, previous_version="2")
    check(root, previous_version="3")
    if scenario == "thought":
        return
    record = request_state.load_state()["bots"]["1"]
    service = Service(Panels(tg.bot, Store(1, keys=tmp_path / "keys")), None)
    await service.toggle("maintenance", True)
    assert not private_delivery.accept_choice(tg.bot, query)
    await service.enter_reserve("incident")
    assert private_delivery.accept_choice(tg.bot, query)
    assert not private_delivery.accept_choice(tg.bot, query)
    await private_delivery.clarify(tg.bot)
    await private_delivery.clarify(tg.bot)
    assert [m.text for m in tg.calls].count(last) == int(scenario == "resend")
    after = request_state.load_state()["bots"]["1"]
    assert "open_delivery" not in after and after["latest"] == record["latest"]
    assert len([r for r in session_log.iter_events() if r["text"] == "Следующее письмо"]) == 2


async def test_restart_and_owner_exit(rig):
    await rig.service.enter_reserve("one")
    epoch = rig.book.epoch
    assert epoch and rig.service.emergency
    mount(rig)
    rig.service = office(rig.bot)
    await rig.service.enter_reserve("one")
    assert rig.service.emergency and rig.service.book.epoch == epoch
    await private(rig, "/admin")
    panel = await click(rig, "⚙️ Система")
    await click(rig, "🟢 Завершить", panel, uid=2)
    assert rig.service.book.epoch == epoch
    await click(rig, "🟢 Завершить", panel)
    assert not rig.service.book.epoch
    await rig.service.enter_reserve("one")
    assert not rig.service.emergency and not rig.service.book.epoch
    await rig.service.enter_reserve("two")
    with pytest.raises(Unavailable):
        await rig.service.toggle("maintenance", False, expected_epoch=epoch)
    assert rig.service.book.epoch and rig.service.book.epoch != epoch


async def test_queue_conflict_preserves_messages(rig):
    with rig.book.db() as db:
        db.execute("INSERT INTO queue(key,kind,state) VALUES('old','dm','waiting')")
    with pytest.raises(Unavailable):
        await rig.service.enter_reserve("incident")
    assert not rig.book.epoch and not rig.book.setting("reserve_incident")
    with rig.book.db() as db:
        assert db.execute("SELECT state FROM queue WHERE key='old'").fetchone()[0] == "waiting"


async def test_revocation_in_reserve(rig):
    first = await rig.active()
    await rig.agree()
    await rig.service.enter_reserve("incident")
    await rig.text("Вопрос", parent=first)
    await flush(rig)
    rig.store.revoke(rig.room, 2)
    await rig.service.toggle("maintenance", False)
    await flush(rig)
    assert not any(row.get("text") == "Вопрос" for row in rig.rows())
