"""Владелец выбирает общий образ. Тексты и доступ к новостям проверяются без сети."""
import json

import pytest
from test_admin_expansion import rig as admin_rig
from test_groups import OWNER
from test_mvp_telegram import attach
from test_owner import click, mount, private, saved
from test_war import TEXT
from test_war import model as news_model

from bot import lisa_mode, llm, request_runtime, session_log, userctx
from bot.groups import voice
from bot.owner import compose
from bot.services import apples, dialogue_memory

rig = admin_rig
model = news_model
pytestmark = pytest.mark.asyncio
MARK = "собирательный дух матерей"


async def switch(r, enabled):
    await private(r, "/war")
    await click(r, "Включить" if enabled else "Выключить")
    assert lisa_mode.current() is enabled


async def test_owner_only_versioned_switch_and_one_voice(rig):
    menu = await private(rig, "/war")
    await click(rig, "Включить", menu, uid=42)
    assert not lisa_mode.current()
    await switch(rig, True)
    await switch(rig, False)
    await click(rig, "Включить", menu)
    assert not lisa_mode.current()
    await switch(rig, True)
    mount(rig)
    for mode in apples.MODES:
        edition = apples.active_edition()
        data = edition.surroundings(edition.defaults(mode))
        parts = edition.sections(mode, dialogue=mode == "reaction", sources=data)
        prompt = "\n".join([*parts.values(), *data.values()])
        assert MARK in prompt and "неволе" not in prompt
        assert MARK in "\n".join(edition.chooser(mode).values())
        if mode == "free":
            assert "Супу на одну тарелку." in prompt
    assert MARK in voice.group_edition().prompts["core/lisa.md"]
    await switch(rig, False)
    assert MARK not in apples.active_edition().prompts["core/lisa.md"]


async def test_live_group_reply_after_switch_uses_current_voice(rig):
    welcome = await rig.active()
    await rig.agree()
    await switch(rig, True)
    await rig.text("У меня поспели яблоки", parent=welcome)
    assert rig.rows()[-1]["text"] == "Ответ Лизы"
    assert MARK in llm._completion.await_args.args[1][0]["content"]
    await switch(rig, False)
    await rig.text("У меня поспели груши", parent=welcome)
    system, data = llm._completion.await_args.args[1]
    assert MARK not in system["content"]
    assert "груши" in data["content"] and "яблоки" not in data["content"]


async def test_live_private_conversation_keeps_modes_separate(rig, monkeypatch):
    await request_runtime.shutdown()
    attach(rig, monkeypatch)
    try:
        await switch(rig, True)
        await private(rig, "Принесли яблоки.")
        assert MARK in llm._completion.await_args.args[1][0]["content"]
        await switch(rig, False)
        await private(rig, "Принесли груши.")
        system, data = llm._completion.await_args.args[1]
        assert MARK not in system["content"]
        assert "груши" in data["content"] and "яблоки" not in data["content"]
    finally:
        await request_runtime.shutdown()


async def test_history_resumes_in_each_mode(rig):
    await rig.active()
    await rig.agree()
    with userctx.user_scope(OWNER):
        for index, text in enumerate(("яблоки", "груши", "вишни"), 1):
            if index > 1:
                await switch(rig, index == 2)
            session_log.append_required(session_id="modes", role="user", kind="note", text=text,
                                        message_id=index, metadata={"dialogue": True})
            rig.store.append(rig.room, uid=2, at=rig.now, text=text, ids=[400 + index])
        for enabled, expected in [(False, ["яблоки", "вишни"]), (True, ["груши"])]:
            if enabled:
                await switch(rig, True)
            entries = dialogue_memory.context(rig.bot.id, None, apples.active_edition(), sources=["history"])
            assert [row["text"] for row in entries["history"]] == expected
            assert [r["text"] for r in compose.recent(rig.runtime, rig.room, 10000)] == expected


async def test_new_publication_keeps_voice_across_change_and_delivers_without_new_confirmation(rig):
    await rig.active()
    await switch(rig, True)
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Дневник")
    preview = await click(rig, "Продолжить")
    payload = llm._completion.await_args.args[1]
    assert MARK in payload[0]["content"]
    assert "Военное положение" in json.loads(payload[1]["content"])["circumstances"]
    await switch(rig, False)
    await click(rig, "Отправить", preview)
    row = rig.rows()[-1]
    assert row["text"] == preview.text
    assert not row.get("wartime")


async def test_ready_entry_has_both_modes_and_unchanged_text(rig):
    await rig.active()
    await switch(rig, True)
    original = saved(rig, "Супу на одну тарелку.")
    await switch(rig, False)
    await private(rig, "/send", original)
    preview = await click(rig, "Группа")
    header = rig.sent[-2][0].text
    assert "Образ записи · Военное положение" in header and "Текущий режим · Обычный" in header
    assert preview.text == "Супу на одну тарелку."
    llm._completion.assert_not_awaited()


async def test_news_uses_the_selected_voice_and_keeps_it_for_variant(rig, model):
    await private(rig, "/news " + TEXT)
    assert MARK not in model.await_args.args[1][0]["content"]
    await switch(rig, True)
    result = await private(rig, "/news " + TEXT)
    assert MARK in model.await_args.args[1][0]["content"]
    await switch(rig, False)
    await click(rig, "Ещё вариант", result)
    assert MARK in model.await_args.args[1][0]["content"]
    assert not lisa_mode.current()
