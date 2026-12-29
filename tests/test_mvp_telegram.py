"""Контракты aiogram с транспортом без сети."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.methods import AnswerCallbackQuery, GetUpdates
from aiogram.types import Update
from test_admin_expansion import rig as admin_rig
from test_groups import OWNER, channel, user
from test_owner import click, mount, private

from bot import apple_telegram, recovery, request_runtime, session_log, userctx
from bot.services import waiting_messages, war_voice

pytestmark = pytest.mark.asyncio
rig = admin_rig


def dm(mid, text, uid=OWNER):
    return Update.model_validate({
        "update_id": mid,
        "message": {"date": 1750000000, "message_id": mid, "chat": channel(uid),
                    "from": user(uid), "text": text},
    })


def events():
    with userctx.user_scope(OWNER):
        return list(session_log.iter_events())


def attach(r, monkeypatch):
    # Так же, как в main.run_bot, общий обработчик подключается последним.
    monkeypatch.setattr(apple_telegram.router, "_parent_router", None)
    r.dp.include_router(apple_telegram.router)


@pytest_asyncio.fixture
async def full(rig, monkeypatch):
    await request_runtime.shutdown()
    attach(rig, monkeypatch)
    monkeypatch.setattr(apple_telegram, "_write", AsyncMock())
    yield rig
    await request_runtime.shutdown()


async def test_polling_confirmation_after_storage(full):
    r = full
    seen = []
    second_call = asyncio.Event()
    allow_finish = asyncio.Event()
    entered = asyncio.Event()
    r.bot.me.return_value = SimpleNamespace(username="test_bot", full_name="test")
    r.bot.session.timeout = 1

    async def transport(bot, method, **kwargs):
        if isinstance(method, GetUpdates):
            seen.append(method.offset)
            if len(seen) == 1:
                return [dm(301, "Вход для проверки очереди")]
            second_call.set()
            await asyncio.Event().wait()
        return True

    async def slow_entry(handler, event, data):
        entered.set()
        await allow_finish.wait()
        return await handler(event, data)

    r.bot.session.side_effect = transport
    r.dp.update.outer_middleware(slow_entry)
    from bot.intake import DurableDispatcher
    dp = DurableDispatcher()
    dp.feed_update = r.dp.feed_update
    task = asyncio.create_task(dp._polling(r.bot, handle_as_tasks=False))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not second_call.is_set()
        allow_finish.set()
        await asyncio.wait_for(second_call.wait(), 15)
        before = len(events())
        assert seen == [None, 302] and before == 1
        allow_finish.set()
        await asyncio.wait_for(asyncio.gather(*tuple(r.dp._handle_update_tasks)), 15)
        assert any(row.get("telegram_message_id") == 301 for row in events())
    finally:
        allow_finish.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_offline_commands_once(full, monkeypatch):
    r = full
    generate = AsyncMock(return_value=SimpleNamespace(terminal_text=lambda: "Тестовый ответ"))
    monkeypatch.setattr(waiting_messages, "generate_finding", generate)
    updates = [dm(mid, text) for mid, text in enumerate(["/admin", "/send", "/waiting"], 401)]
    r.runtime.replaying = True
    r.bot.get_updates = AsyncMock(side_effect=[updates, []])
    ok = await recovery.process_offline_backlog(r.bot, r.dp, allowed_updates=r.dp.resolve_used_update_types())
    offsets = [call.kwargs["offset"] for call in r.bot.get_updates.await_args_list]
    print("backlog", offsets, "replies", len(r.sent), "model", generate.await_count)
    assert ok and offsets == [None, 404] and len(r.sent) == 1 and not events()
    assert r.sent[0][0].text == "Я вернулась."
    generate.assert_not_awaited()
    r.runtime.replaying = False
    for mid, text in enumerate(["/admin", "/send", "/waiting"], 501):
        n = len(r.sent)
        await r.dp.feed_update(r.bot, dm(mid, text))
        assert len(r.sent) > n
    generate.assert_awaited_once()


async def test_owner_button_ack_timeout(full):
    r = full
    screen = await private(r, "/admin")
    assert screen.reply_markup
    seen = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            seen.append(method.text)
            if len(seen) == 1:
                raise TimeoutError("offline simulation")
        return True

    r.bot.session.side_effect = transport
    await click(r, "📊 Статистика", msg=screen)
    await click(r, "📊 Статистика", msg=screen)
    print("own: ack", seen, "total screens", len(r.sent))
    assert seen[0] is None and "устарела" in seen[1]
    assert len(r.sent) == 2 or r.bot.edit_message_text.called


@pytest.mark.parametrize("uid,data,expected", [
    (OWNER, "ctx:redo", 1),
    (OWNER, "own:old:0", 1),
    (OWNER, "grp:unknown:old:later", 1),
    (OWNER, "obsolete", 1),
    (907, "ctx:redo", 1),
])
async def test_callback_ack_matrix(full, uid, data, expected):
    r = full
    raw = {"update_id": 610, "callback_query": {
        "from": user(uid), "id": "620", "chat_instance": "instance", "data": data,
        "message": {"date": 0, "message_id": 605, "chat": channel(uid)},
    }}
    update = Update.model_validate(raw)
    kind = type(update.callback_query.message).__name__
    assert kind == "InaccessibleMessage"
    await r.dp.feed_raw_update(r.bot, raw)
    ack = sum(isinstance(c.args[1], AnswerCallbackQuery) for c in r.bot.session.await_args_list)
    print("callback", kind, uid, data, ack)
    assert ack == expected and not r.sent
    apple_telegram._write.assert_not_awaited()


async def test_war_source_after_router_restart(full, monkeypatch):
    r = full
    await private(r, "/news")
    await click(r, "Прислать свою")
    assert "следующим" in r.sent[-1][0].text
    # Новое меню после потери оперативной памяти. Хранилище и bot_id те же.
    mount(r)
    attach(r, monkeypatch)
    text = "Материал для отдельной команды о событиях в городе, без личного обращения."
    from bot.services import war_news
    monkeypatch.setattr(war_news, "manual", AsyncMock(side_effect=war_news.Unreadable))
    await r.dp.feed_update(r.bot, dm(702, text))
    apple_telegram._write.assert_not_awaited()
    rows = [e for e in events() if e.get("text") == text]
    print("war after remount", [(x["kind"], x.get("metadata", {}).get("dialogue")) for x in rows])
    assert len(rows) == 1 and rows[0]["kind"] == "war" and not rows[0]["metadata"].get("dialogue")


async def test_group_ack_precedes_membership(full):
    r = full
    await r.active()
    await r.text("/start g_" + r.room.invite, uid=2, chat=2)
    panel = r.sent[-1][0]
    entered = asyncio.Event()
    release = asyncio.Event()
    r.bot.session.reset_mock()

    async def check(chat, uid):
        entered.set()
        await release.wait()
        return SimpleNamespace(status="member")

    def answers():
        return sum(isinstance(c.args[1], AnswerCallbackQuery) for c in r.bot.session.await_args_list)

    r.bot.get_chat_member.side_effect = check
    task = asyncio.create_task(r.press(panel, uid=2))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        before = answers()
    finally:
        release.set()
        await asyncio.wait_for(task, 8)
    print("group ack before/after membership", before, answers())
    assert before == 1 and answers() == 1 and "2" in r.room.grants


async def test_war_repeated_update_vs_waiting(full, monkeypatch):
    r = full
    generate = AsyncMock(return_value=SimpleNamespace(terminal_text=lambda: "Тестовая находка"))
    monkeypatch.setattr(waiting_messages, "generate_finding", generate)
    personal = AsyncMock(return_value={"heading": "Здесь.", "dateline": "", "text": "Тестовая реплика",
                                       "anchor": "реплика", "lead": "Повод."})
    monkeypatch.setattr(war_voice, "personal", personal)
    from bot.services import news_day
    rows = [dict(text="Новость", id=str(i), issue=news_day.issue_date().isoformat(),
                 date="2026-12-28T10:00:00+03:00", title="Тема") for i in range(3)]
    doc = news_day.load(r.bot.id, news_day.issue_date())
    doc.update(names=["АСИ"], articles={r["id"]: r for r in rows}, selected=["0", "1", "2"],
               ready=True, frozen=True, used=[], sending={})
    news_day.save(doc)
    monkeypatch.setattr(war_voice, "occasion", AsyncMock(side_effect=lambda choices: (choices[0], "plain")))
    await private(r, "/news")
    personal.assert_awaited_once()
    personal.reset_mock()
    counts = []
    for mid, cmd in [(800, "/waiting"), (801, "/news")]:
        n = len(r.sent)
        update = dm(mid, cmd)
        for _ in range(2):
            await r.dp.feed_update(r.bot, update)
        counts.append(len(r.sent) - n)
    print("replay /waiting and /news", counts, "generations", generate.await_count, personal.await_count)
    assert counts == [1, 2] and generate.await_count == 1 and personal.await_count == 1
    assert [msg.text for msg, _ in r.sent[-2:]] == [
        f"Подборка за {news_day.label(news_day.issue_date())}\nЛенты прочитаны · АСИ", "Здесь.\nТестовая реплика"]
    await r.dp.feed_update(r.bot, dm(802, "/news"))
    assert personal.await_count == 2


async def test_offline_pages_all_messages(full):
    r = full
    r.bot.get_updates = AsyncMock(side_effect=[
        [dm(812, "Первое"), dm(813, "/ask секрет")], [dm(814, "Второе"), dm(815, "/poem")], []
    ])
    assert await recovery.process_offline_backlog(r.bot, r.dp)
    await request_runtime._active[(r.bot.id, OWNER)].task
    apple_telegram._write.assert_awaited_once()
    assert [e["text"] for e in apple_telegram._write.await_args.kwargs["offline"]] == ["Первое", "Второе"]
    assert [e["text"] for e in events()] == ["Первое", "Второе"]


async def test_ambiguous_source_waits_for_author(full, monkeypatch):
    from bot.owner.war import pending_input
    from bot.services import dialogue_memory

    r = full
    monkeypatch.setattr(dialogue_memory, "question_for", lambda *args: {"event_id": "ask", "text": "Что?"})
    await private(r, "/news")
    await click(r, "Прислать свою")
    mount(r)
    attach(r, monkeypatch)
    await r.dp.feed_update(r.bot, dm(901, "Текст для выбора"))
    assert pending_input(r.bot.id, OWNER)["material"] and [e["text"] for e in events()] == ["/news"]
    mount(r)
    attach(r, monkeypatch)
    r.bot.get_updates = AsyncMock(return_value=[])
    await recovery.process_offline_backlog(r.bot, r.dp)
    await click(r, "Для разговора")
    assert not pending_input(r.bot.id, OWNER)
    answer, = [e for e in events() if e["kind"] != "war"]
    assert answer["metadata"]["ask_event_id"] == "ask"


async def test_offline_source_is_quarantined(full):
    from bot.owner.war import pending_input

    r = full
    await private(r, "/news")
    await click(r, "Прислать свою")
    r.bot.get_updates = AsyncMock(side_effect=[[dm(910, "Текст во время простоя")], []])
    await recovery.process_offline_backlog(r.bot, r.dp)
    assert pending_input(r.bot.id, OWNER)["material"] and [e["text"] for e in events()] == ["/news"]
    await click(r, "Отмена")
    assert not pending_input(r.bot.id, OWNER) and [e["text"] for e in events()] == ["/news"]
    apple_telegram._write.assert_not_awaited()


async def test_disk_error_stops_offset_and_restart_links_raw(full, monkeypatch):
    from bot.errors import VaultError
    from bot.intake import DurableDispatcher

    r = full
    dp = DurableDispatcher()
    dp.feed_update = r.dp.feed_update
    update = dm(950, "Вход при сбое")
    original = session_log.append_required

    def fail(**kwargs):
        original(**kwargs)
        raise VaultError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(session_log, "append_required", fail)
        with pytest.raises(VaultError):
            await dp._process_update(r.bot, update)
    assert len(events()) == 1
    r.bot.get_updates = AsyncMock(side_effect=[[update], []])
    assert await recovery.process_offline_backlog(r.bot, dp)
    await request_runtime._active[(r.bot.id, OWNER)].task
    assert len(events()) == 1
    apple_telegram._write.assert_awaited_once()


async def test_waiting_decision_does_not_swallow_new_letters(full):
    from bot.owner.war import pending_input

    r = full
    await private(r, "/news")
    await click(r, "Прислать свою")
    r.bot.get_updates = AsyncMock(side_effect=[[
        dm(920, "Материал"), dm(921, "А ещё привет"), dm(922, "/send"), dm(923, "Как ты?"),
    ], []])
    assert await recovery.process_offline_backlog(r.bot, r.dp)
    await request_runtime._active[(r.bot.id, OWNER)].task
    assert pending_input(r.bot.id, OWNER)["material"]["source"][0] == "Материал"
    assert [e["text"] for e in events() if e["kind"] != "war"] == ["А ещё привет", "Как ты?"]
    assert [e["text"] for e in events() if e["kind"] == "war"] == ["/news"]
    apple_telegram._write.assert_awaited_once()
