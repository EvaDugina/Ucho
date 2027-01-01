"""Образ личных диалогов, отдельных бесед и рассылок проверяется без сети."""
import json

import pytest
from test_admin_expansion import rig as admin_rig
from test_groups import CHAT, OWNER, at
from test_mvp_telegram import attach
from test_owner import click, mount, private, saved
from test_war import TEXT
from test_war import model as news_model

from bot import lisa_mode, llm, request_runtime, session_log, userctx
from bot.groups import voice
from bot.llm_schema import Completion
from bot.owner import compose
from bot.services import apples, dialogue_memory

rig = admin_rig
model = news_model
pytestmark = pytest.mark.asyncio
MARK = "собирательный дух матерей"


@pytest.mark.parametrize("previous", [False, True])
async def test_old_setting_initializes_chats_once(rig, previous):
    path = lisa_mode._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(wartime=previous, version=14)), "utf-8")
    await rig.active()
    assert lisa_mode.state(CHAT) == (previous, 14)
    await switch(rig, not previous)
    mount(rig)
    assert lisa_mode.state(OWNER)[0] == lisa_mode.state(35)[0] == (not previous)
    assert all(v == previous for v in lisa_mode.modes([CHAT, -701, -100000011]).values())
    await switch(rig, not previous, CHAT)
    assert not lisa_mode.change(previous, 14, CHAT)
    await switch(rig, previous)
    assert lisa_mode.state(CHAT)[0] is not previous
    assert lisa_mode.state(-701)[0] is previous


@pytest.mark.parametrize("enabled", [False, True])
async def test_broadcast_selects_one_voice_or_keeps_existing_text(rig, enabled):
    await rig.active()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    await switch(rig, True, -701)
    await private(rig, "/send")
    choice = await click(rig, "Во все беседы")
    assert "разные образы" in choice.text
    await click(rig, lisa_mode.label(enabled))
    await click(rig, "Дневник")
    preview = await click(rig, "Продолжить")
    assert (MARK in llm._completion.await_args.args[1][0]["content"]) is enabled
    assert "history" not in json.loads(llm._completion.await_args.args[1][1]["content"])
    target, other = (-701, CHAT) if enabled else (CHAT, -701)
    header = rig.sent[-2][0].text
    assert f"Группа {target}" in header and f"Группа {other}" not in header
    await switch(rig, not enabled, target)
    await click(rig, "Отправить во все (1)", preview)
    assert [m.chat.id for m, _ in rig.sent if m.chat.id < 0 and m.text == preview.text] == [target]
    await switch(rig, enabled, target)
    llm._completion.reset_mock()
    await private(rig, "/send", saved(rig, "Перенос"))
    ready = await click(rig, "Во все беседы")
    assert "разные образы" in rig.sent[-2][0].text
    await click(rig, "Отправить во все (2)", ready)
    assert {m.chat.id for m, _ in rig.sent if m.chat.id < 0 and m.text == "Перенос"} == {CHAT, -701}
    llm._completion.assert_not_awaited()


async def switch(r, enabled, chat=None):
    await private(r, "/war")
    if chat is not None:
        await click(r, f"Беседа · Группа {chat} ·")
    await click(r, "Включить" if enabled else "Выключить")
    assert lisa_mode.state(chat)[0] is enabled


async def test_owner_only_versioned_switch_and_private_voice(rig):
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
    assert not lisa_mode.state(CHAT)[0]
    await switch(rig, False)
    assert MARK not in apples.active_edition().prompts["core/lisa.md"]


async def test_live_group_reply_after_switch_uses_current_voice(rig):
    welcome = await rig.active()
    await rig.agree()
    await rig.join(chat=-701)
    await rig.press(rig.sent[-1][0])
    second = rig.sent[-1][0]
    rig.store.grant(rig.runtime.rooms[-701], 2)
    await switch(rig, True, CHAT)
    replies = {}
    for chat, parent, fruit in [(CHAT, welcome, "яблоки"), (-701, second, "сливы")]:
        await rig.text(f"У меня поспели {fruit}", parent=parent, chat=chat)
        replies[chat] = rig.sent[-1][0]
        assert replies[chat].text == "Ответ Лизы"
        assert (MARK in llm._completion.await_args.args[1][0]["content"]) == (chat == CHAT)
    await switch(rig, False, CHAT)
    await switch(rig, True)
    for chat, fruit, other in [(CHAT, "яблоки", "сливы"), (-701, "сливы", "яблоки")]:
        await rig.text("Собрали урожай", parent=replies[chat], chat=chat)
        system, data = llm._completion.await_args.args[1]
        assert MARK not in system["content"]
        assert "Собрали урожай" in data["content"] and fruit in data["content"] and other not in data["content"]


async def test_group_switch_in_queue_and_during_choice(rig, monkeypatch):
    welcome = await rig.active()
    await rig.agree()
    generate = rig.runtime.generate
    complete = llm._completion.side_effect

    async def queued(*args):
        assert lisa_mode.change(True, 0, CHAT)
        return await generate(*args)

    async def in_flight(task, messages, temperature):
        assert MARK in messages[0]["content"]
        if task == "lisa_choose":
            assert lisa_mode.change(False, 1, CHAT)
        return await complete(task, messages, temperature)

    monkeypatch.setattr(rig.runtime, "generate", queued)
    llm._completion.side_effect = in_flight
    await rig.text("Вопрос из очереди", parent=welcome)
    assert not lisa_mode.current()
    assert rig.rows()[-1]["text"] == "Ответ Лизы" and rig.rows()[-1]["wartime"]
    assert "Вопрос из очереди" in llm._completion.await_args.args[1][1]["content"]


async def test_group_sunday_uses_its_own_mode(rig):
    await rig.active()
    await rig.agree()
    await switch(rig, True, CHAT)
    rig.now = at("2026-04-12 07:00")
    await rig.tick()
    assert rig.rows()[-1]["kind"] == "sunday" and rig.rows()[-1]["wartime"]
    assert MARK in llm._completion.await_args.args[1][0]["content"]
    assert not lisa_mode.current()


async def test_failed_edit_recovers_its_own_voice(rig):
    await rig.active()
    await private(rig, "/send", saved(rig))
    await click(rig, "Группа")
    await switch(rig, True, CHAT)
    # Вернуться к предпросмотру после закрытия меню образов.
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "Вернуться")
    prompt = await click(rig, "Сказать, что изменить")
    llm._completion.side_effect = [
        Completion('{"mask":"artist"}', "stub"),
        Completion("{}", "stub"), Completion("{}", "stub"),
        Completion('{"mask":"plain"}', "stub"),
        Completion('{"text":"Снег","mood":"тихо"}', "stub"),
    ]
    await private(rig, "Замени дождь на снег", prompt)
    await switch(rig, False, CHAT)
    rig.start()
    mount(rig)
    await private(rig, "/admin")
    await click(rig, "Требуют")
    await click(rig, "Вернуться")
    edited = await click(rig, "Повторить правку")
    assert edited.text == "Снег"
    assert "Образ записи · Военное положение" in rig.sent[-2][0].text
    assert "Текущий режим · Обычный" in rig.sent[-2][0].text


async def test_live_private_conversation_continues_after_switch(rig, monkeypatch):
    await request_runtime.shutdown()
    attach(rig, monkeypatch)
    complete = llm._completion.side_effect

    async def generate(task, messages, temperature):
        if task == "lisa_memory":
            return Completion('{"items":[]}', "stub")
        return await complete(task, messages, temperature)

    llm._completion.side_effect = generate
    try:
        await switch(rig, True)
        for uid, fruit in [(OWNER, "яблоки"), (35, "сливы")]:
            await rig.text(f"Принесли {fruit}.", uid=uid, chat=uid)
            assert MARK in llm._completion.await_args.args[1][0]["content"]
        await switch(rig, False)
        for uid, fruit, other in [(OWNER, "яблоки", "сливы"), (35, "сливы", "яблоки")]:
            await rig.text("Принесли груши.", uid=uid, chat=uid)
            system, data = llm._completion.await_args.args[1]
            assert MARK not in system["content"]
            assert "груши" in data["content"] and fruit in data["content"] and other not in data["content"]
    finally:
        await request_runtime.shutdown()


async def test_history_in_both_modes_includes_previous_messages(rig):
    await rig.active()
    await rig.agree()
    with userctx.user_scope(OWNER):
        for index, text in enumerate(("яблоки", "груши", "вишни"), 1):
            if index > 1:
                await switch(rig, index == 2)
            session_log.append_required(session_id="modes", role="user", kind="note", text=text,
                                        message_id=index, metadata={"dialogue": True})
            rig.store.append(rig.room, uid=2, at=rig.now, text=text, ids=[400 + index])
        expected = ["яблоки", "груши", "вишни"]
        for enabled in (False, True):
            if enabled:
                await switch(rig, True)
            entries = dialogue_memory.context(rig.bot.id, None, apples.active_edition(), sources=["history"])
            assert [row["text"] for row in entries["history"]] == expected
            assert [r["text"] for r in compose.recent(rig.runtime, rig.room, 10000)] == expected


async def test_memory_unifies_old_index_and_respects_user_bot_and_flags(rig):
    edition = apples.active_edition()
    bot_id = rig.bot.id

    def add(mid, text, wartime):
        session_log.append_required(session_id="shared", role="user", kind="note", text=text,
                                    message_id=mid, metadata={"dialogue": True, "wartime": wartime})

    async def extract(task, messages, temperature):
        assert task == "lisa_memory"
        inputs = json.loads(messages[1]["content"])
        items = [dict(turn=t["turn"], kind="fact", topic="город", detail=t["user"], keywords=[]) for t in inputs]
        return Completion(json.dumps({"items": items}), "stub")

    llm._completion.side_effect = extract
    with userctx.user_scope(OWNER):
        add(1, "Казань", False)
        add(2, "Тула", True)
        add(3, "Орёл", False)
        turns = dialogue_memory._turns(bot_id)
        # Старый индекс объединял в одну порцию несоседние реплики одного режима.
        assert await dialogue_memory.refresh(bot_id, edition, turns=turns[::2])
        assert await dialogue_memory.refresh(bot_id, edition, turns=turns[1::2])
        llm._completion.reset_mock()
        await switch(rig, True)
        llm._completion.assert_not_awaited()
        context, _ = await dialogue_memory.collect(bot_id, None, edition, ["history"], None, None)
        assert "memories" not in context
        llm._completion.assert_not_awaited()
        context, ok = await dialogue_memory.collect(bot_id, None, edition, ["memory"], None, None)
        assert ok and "history" not in context
        assert [row["detail"] for row in context["memories"]] == ["Орёл"]
        assert llm._completion.await_count
        llm._completion.reset_mock()
        await switch(rig, False)
        assert await dialogue_memory.refresh(bot_id, edition)
        llm._completion.assert_not_awaited()
        assert not dialogue_memory.context(bot_id + 1, None, edition)
    with userctx.user_scope(OWNER + 1):
        assert not dialogue_memory.context(bot_id, None, edition)


async def test_send_reuses_material_but_changes_voice_on_edit_and_new_variant(rig):
    await rig.active()
    await private(rig, "/send")
    await click(rig, "Группа")
    menu = await click(rig, "Дневник")
    await switch(rig, True, CHAT)
    draft = await click(rig, "Продолжить", menu)
    original = llm._completion.await_args.args[1]
    assert MARK in original[0]["content"]
    await switch(rig, False, CHAT)
    prompt = await click(rig, "Сказать, что изменить", draft)
    edit = await private(rig, "Чуть короче", prompt)
    system, data = llm._completion.await_args.args[1]
    assert MARK not in system["content"] and "Военное положение" not in data["content"]
    assert json.loads(data["content"])["draft"] == draft.text
    await switch(rig, True, CHAT)
    await click(rig, "Ещё вариант", edit)
    await click(rig, "✓")
    assert llm._completion.await_args.args[1] == original


async def test_new_publication_keeps_voice_across_change_and_delivers_without_new_confirmation(rig):
    await rig.active()
    await switch(rig, True, CHAT)
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Дневник")
    preview = await click(rig, "Продолжить")
    payload = llm._completion.await_args.args[1]
    assert MARK in payload[0]["content"]
    assert "Военное положение" in json.loads(payload[1]["content"])["circumstances"]
    await switch(rig, False, CHAT)
    await click(rig, "Отправить", preview)
    row = rig.rows()[-1]
    assert row["text"] == preview.text
    assert row["wartime"]


async def test_ready_entry_has_both_modes_and_unchanged_text(rig):
    await rig.active()
    await switch(rig, True)
    original = saved(rig, "Супу на одну тарелку.")
    await private(rig, "/send", original)
    preview = await click(rig, "Группа")
    header = rig.sent[-2][0].text
    assert "Образ записи · Военное положение" in header and "Текущий режим · Обычный" in header
    assert preview.text == "Супу на одну тарелку."
    llm._completion.assert_not_awaited()


async def test_news_variant_uses_current_voice(rig, model):
    await private(rig, "/news " + TEXT)
    assert MARK not in model.await_args.args[1][0]["content"]
    await switch(rig, True)
    result = await private(rig, "/news " + TEXT)
    assert MARK in model.await_args.args[1][0]["content"]
    await switch(rig, False)
    await click(rig, "Ещё вариант", result)
    assert MARK not in model.await_args.args[1][0]["content"]
    assert not lisa_mode.current()
