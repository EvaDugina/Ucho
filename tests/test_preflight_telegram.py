"""Сценарии для 969d24c. Запуск только в Docker, без Telegram и сети."""

from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from test_admin_expansion import flush
from test_admin_expansion import rig as rig_fixture
from test_delegates import dm, grant, tap, update
from test_groups import CHAT, OWNER, channel, user
from test_owner import click, mount, private
from test_war import ANSWER, TEXT
from test_war import model as model_fixture

from bot import recovery, session_log, userctx
from bot.owner.war import pending_input
from bot.services import apples, war_news

rig = rig_fixture
model = model_fixture

pytestmark = pytest.mark.asyncio


async def test_war_send_resume(rig, model):
    await rig.active()
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "О войне")
    await click(rig, "Прислать свою")
    assert pending_input(rig.bot.id, OWNER)["target"]
    mount(rig)
    await private(rig, TEXT)
    await click(rig, "Продолжить")
    preview = await click(rig, "Без адресата")
    assert preview.text == ANSWER
    assert not pending_input(rig.bot.id, OWNER)
    assert not any(row["text"] == ANSWER for row in rig.rows())
    print("WAR draft after remount OK")


async def test_revoked_before_source(rig, model):
    await rig.active()
    g = grant(rig, role="admin")
    g.options["war"] = True
    update(rig, g)
    await dm(rig, "/war")
    await tap(rig, "Прислать свою")
    assert pending_input(rig.bot.id, g.uid)
    g.options["war"] = False
    update(rig, g)
    mount(rig)
    await dm(rig, TEXT)
    assert not pending_input(rig.bot.id, g.uid)
    assert not model.await_count
    with userctx.user_scope(g.uid):
        assert not [row for row in session_log.iter_events() if row["text"] == TEXT]
    print("WAR revoked OK")


async def test_old_link(rig, model, monkeypatch):
    read = AsyncMock(side_effect=war_news.Unreadable)
    monkeypatch.setattr(war_news, "manual", read)
    await private(rig, "/war")
    await click(rig, "Прислать свою")
    mount(rig)
    await private(rig, "https://example.org/event")
    assert read.await_count == 1 and not model.await_count
    assert "Не удалось" in rig.sent[-1][0].text
    print("WAR URL after remount OK")


@pytest.mark.parametrize("direct", [False, True])
async def test_offline_group(rig, monkeypatch, direct):
    await rig.active()
    await rig.agree()
    rig.runtime.replaying = True
    generate = AsyncMock(return_value={"text": "Письмо группе", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    updates = []
    for i in range(3):
        mid = rig.n + 1 + i
        tag = direct and i == 1
        text = ("@lisa_test_bot " if tag else "") + "Слышишь?"
        updates.append(
            Update.model_validate(
                {
                    "update_id": mid,
                    "message": {
                        "date": rig.now,
                        "message_id": mid,
                        "chat": channel(CHAT),
                        "from": user(2),
                        "text": text,
                        "entities": [dict(type="mention", offset=0, length=14)] if tag else [],
                    },
                }
            )
        )
    rig.n += 3
    rig.bot.get_updates = AsyncMock(side_effect=[updates, []])
    assert await recovery.process_offline_backlog(rig.bot, rig.dp)
    rig.runtime.replaying = False
    await flush(rig)
    print("GROUP mention", direct, generate.await_count)
    assert generate.await_count == int(direct)
    assert sum(m.text == "Письмо группе" for m, _ in rig.sent) == int(direct)
