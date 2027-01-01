"""Сквозные проверки подборки с изолированными Telegram, моделью и хранилищем."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import rig as admin_rig
from test_groups import CHAT, OWNER
from test_owner import choose_model, click, mount, private
from test_owner_review import buttons

from bot import lisa_mode, llm, request_runtime
from bot.llm_schema import Completion
from bot.owner.ledger import office
from bot.owner.publications import Publications
from bot.services import garden_weather

pytestmark = pytest.mark.asyncio
rig = admin_rig


def latest(r, prefix, uid=OWNER):
    return next(m for m, _ in reversed(r.sent) if m.chat.id == uid and any(
        title.startswith(prefix) for title in buttons(m)))


async def counts(r, rows, uid=OWNER, room="Группа"):
    await r.text("/send", uid=uid, chat=uid)
    panel = await click(r, room, uid=uid)
    for row in rows:
        await r.press(panel, index=2, row=row, uid=uid)
        panel = r.sent[-1][0]
    return await click(r, "Продолжить", panel, uid)


async def start(r, rows, uid=OWNER, room="Группа"):
    menu = await counts(r, rows, uid, room)
    return await click(r, "Продолжить", menu, uid)


def current(r):
    return next(iter(office(r.bot).publisher.book.items.values()))


def results(r):
    return [m for m, _ in r.sent if any(label.startswith("Выбрать · №") for label in buttons(m))]


async def test_counts_limits_reset_admin_and_old_button(rig):
    r = rig
    await r.active()
    await private(r, "/admin")
    for title in ("Беседы", "Группа", "Отправить сообщение"):
        zero = await click(r, title)
    assert "0 из 12" in zero.text and not any(t.startswith("Продолжить") for t in buttons(zero))
    await r.press(zero, index=2, row=2)
    await r.press(zero, index=2, row=2)
    assert "1 из 12" in r.sent[-1][0].text
    await r.press(r.sent[-1][0], index=0, row=2)
    assert "0 из 12" in r.sent[-1][0].text
    for _ in range(12):
        await r.press(r.sent[-1][0], index=2)
    menu = r.sent[-1][0]
    assert menu.message_id == zero.message_id and "12 из 12" in menu.text
    assert "+" not in buttons(menu) and current(r).selection.counts == {"free": 12}
    assert "0 из 12" in (await click(r, "Сбросить")).text
    llm._completion.assert_not_awaited()


async def test_owner_can_prepare_selection_during_maintenance_but_cannot_send(rig):
    r = rig
    await r.active()
    await r.service.toggle("maintenance", True)
    await start(r, [0, 2])
    assert len(results(r)) == 2
    preview = await click(r, "Выбрать", results(r)[0])
    notice = await click(r, "Отправить", preview)
    assert "обслуживание" in notice.text and len(r.rows()) == 1
    await r.service.toggle("maintenance", False)
    await click(r, "Выбрать", results(r)[0])
    await click(r, "Отправить")
    assert r.rows()[-1]["text"] == preview.text and len(r.rows()) == 2


async def test_common_context_and_address_manual_message(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Я купил билет", message_thread_id=18, is_topic_message=True)
    target = r.rows()[-1]["ids"][0]
    async def compose_result(task, data, temperature):
        if task == "lisa_thought":
            return Completion('{"text":"Мысль вслух.","mood":"тихо"}', "stub")
        return await original(task, data, temperature)

    choose_model(monkeypatch, iter([1]))
    original = llm._completion.side_effect
    llm._completion.side_effect = compose_result
    await start(r, [0, 1, 2, 3])
    await click(r, "Одному участнику")
    assert len(results(r)) == 4
    quote, = [m for m, _ in r.sent if m.chat.id == OWNER and "«Я купил билет»" in m.text]
    parents = [kw["reply_parameters"].message_id for m, kw in r.sent if m in results(r)]
    assert parents.count(quote.message_id) == 2
    assert parents.count(current(r).selection.mid) == 2
    calls = llm._completion.await_args_list
    assert len(calls) == 9 and calls[0].args[0] == "group_choice"
    data = [json.loads(c.args[1][1]["content"]) for c in calls]
    assert all(d["history"] == data[0]["history"] for d in data)
    assert len([d for d in data if d.get("reply") == "Я купил билет"]) == 4
    assert garden_weather.current.await_count == 1
    own = await click(r, "Прислать свой", latest(r, "Прислать свой"))
    text = "  мой ответ\n    " + "ю" * 284
    text += "!" * (300 - len(text))
    marks = [dict(type="italic", offset=2, length=9),
             dict(type="text_link", offset=6, length=5, url="https://example.org/")]
    await r.text(text, uid=OWNER, chat=OWNER, parent=own, entities=marks)
    preview, options = r.sent[-1]
    assert [e.model_dump(exclude_none=True) for e in options["entities"]] == marks
    assert preview.text == text and "Ответ участнику" in buttons(preview)
    reply = await click(r, "Ответ участнику")
    assert "Я купил билет" in r.sent[-2][0].text and reply.text == text
    separate = await click(r, "Отдельное сообщение")
    assert "Я купил билет" not in r.sent[-2][0].text
    final = await click(r, "Ответ участнику", separate)
    await click(r, "Отправить", preview)
    assert r.rows()[-1]["text"] == "Я купил билет"
    await click(r, "Отправить", final)
    row = r.rows()[-1]
    assert (row["text"], row["thread"], row["parent"]) == (text, 18, target)
    assert row["entities"] == marks
    assert len(calls) == 9


async def test_link_in_mixed_selection_survives_restart_without_leaking_into_poem(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    target = await r.text("Старая реплика", message_thread_id=87, is_topic_message=True)
    r.now += 86400
    info = await r.bot.get_chat(CHAT)
    info.id, info.username = CHAT, "group_test"
    r.bot.get_chat.side_effect = None
    r.bot.get_chat.return_value = info
    choose_model(monkeypatch, iter(()))
    await start(r, [1, 3])
    await click(r, "По ссылке · стих без адресата")
    await private(r, f"https://t.me/group_test/87/{target.message_id}")
    calls = llm._completion.await_args_list
    assert len(calls) == 4 and not any(c.args[0] == "group_choice" for c in calls)
    data = [json.loads(c.args[1][1]["content"]) for c in calls]
    assert all("history" not in d for d in data)
    assert sum(d.get("reply") == "Старая реплика" for d in data) == 2
    original = current(r).selection.quote_mid
    assert original and len(results(r)) == 2
    r.start()
    mount(r)
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "Вернуться")
    item = current(r)
    assert item.selection.quote_mid and item.selection.quote_mid != original
    assert len(results(r)) == 4 and len(calls) == 4
    question = next(m for m, kw in r.sent if m in results(r) and
                    kw["reply_parameters"].message_id == item.selection.quote_mid)
    preview = await click(r, "Выбрать", question)
    await click(r, "Отправить", preview)
    assert (r.rows()[-1]["parent"], r.rows()[-1]["thread"]) == (target.message_id, 87)


async def test_extra_keeps_versions_and_ignores_late_history(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Дождь")
    n = 0

    async def generate(task, data, temperature):
        nonlocal n
        if task == "lisa_choose":
            return Completion('{"mask":"plain"}', "stub")
        n += 1
        assert "Дождь" in str(data) and "Новый снег" not in str(data)
        return Completion(json.dumps(dict(text=f"Мысль {n}", mood="тихо")), "stub")

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=generate))
    await start(r, [2])
    first, = results(r)
    preview = await click(r, "Выбрать", first)
    await r.text("Новый снег")
    assert "Мысль 1" == preview.text
    assert lisa_mode.change(True, 0, r.room.chat)
    await click(r, "Ещё вариант", first)
    await click(r, "✓")
    assert llm._completion.await_count == 3 and len(results(r)) == 2
    second = results(r)[-1]
    restored = Publications(r.store).items[current(r).id]
    assert [v.wartime for v in restored.selection.variants] == [False, True]
    assert (await click(r, "Выбрать", second)).text == "Мысль 2"
    assert current(r).wartime
    new = await click(r, "Выбрать", first)
    assert not current(r).wartime
    assert new.text == "Мысль 1"
    await click(r, "Отправить", preview)
    await click(r, "Отправить", new)
    await click(r, "Отправить", new)
    await click(r, "Выбрать", second)
    assert [v["text"] for v in r.rows() if v["kind"] == "publication"] == ["Мысль 1"]
    assert not Publications(r.store).items


async def test_new_group_response_requires_fresh_selection(rig):
    r = rig
    welcome = await r.active()
    await r.agree()
    await r.text("Первая ветка")
    await start(r, [0])
    first, = results(r)
    preview = await click(r, "Выбрать", first)
    old = current(r)
    await r.text("Вторая ветка", parent=welcome)
    notice = await click(r, "Отправить", preview)
    assert "уже выступила" in notice.text
    before = llm._completion.await_count
    menu = await click(r, "Новая подборка", notice)
    assert "0 из 12" in menu.text and current(r).id != old.id
    assert current(r).recipients[0]["chat"] == old.recipients[0]["chat"]
    await click(r, "Выбрать", first)
    await click(r, "Отправить", preview)
    assert not current(r).text and not any(row["kind"] == "publication" for row in r.rows())
    assert llm._completion.await_count == before


async def test_failed_variant_retry_and_restart(rig, monkeypatch):
    r = rig
    await r.active()
    fail = True

    async def generate(task, data, temperature):
        nonlocal fail
        if task == "lisa_choose":
            return Completion('{"mask":"plain"}', "stub")
        if fail:
            fail = False
            raise TimeoutError
        return Completion('{"text":"Есть ответ","mood":"тихо"}', "stub")

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=generate))
    await start(r, [0, 2])
    assert len(results(r)) == 1
    retry = latest(r, "Повторить этот")
    assert lisa_mode.change(True, 0, r.room.chat)
    await click(r, "Повторить этот", retry)
    await click(r, "Повторить этот", retry)
    assert len(results(r)) == 2 and llm._completion.await_count == 6
    assert all(v.wartime is False for v in current(r).selection.variants)
    old = results(r)[0]
    r.start()
    mount(r)
    count = len(r.sent)
    await click(r, "Выбрать", old)
    assert len(r.sent) == count
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "Вернуться")
    assert len(results(r)) == 4 and llm._completion.await_count == 6
    await click(r, "Выбрать", results(r)[-1])
    await click(r, "Отправить")
    assert r.rows()[-1]["text"] == "Есть ответ"


async def test_declined_address_does_not_replace_diary_or_silently_retarget(rig, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Вечер в Париже")
    choose_model(monkeypatch, iter([None]))
    await start(r, [0, 1])
    await click(r, "Одному")
    first, = results(r)
    header = latest(r, "Повторить выбор адресата")
    assert "не нашла" in header.text and llm._completion.await_count == 3
    await click(r, "Всей компании", header)
    assert len(results(r)) == 2 and llm._completion.await_count == 5
    assert json.loads(llm._completion.await_args.args[1][1]["content"])["audience"] == "Всей компании"
    await click(r, "Выбрать", first)
    assert current(r).mode == "free" and not current(r).parent


async def test_interrupted_queue_only_resumes_on_demand(rig, monkeypatch):
    r = rig
    await r.active()
    answered = asyncio.Event()
    original = llm._completion.side_effect
    calls = 0

    async def blocked(task, data, temperature):
        nonlocal calls
        if task == "lisa_entry":
            calls += 1
            if calls > 1:
                if calls == 3:
                    answered.set()
                await asyncio.Event().wait()
        return await original(task, data, temperature)

    mock = AsyncMock(side_effect=blocked)
    monkeypatch.setattr(llm, "_completion", mock)
    menu = await counts(r, [0, 0, 0])
    with request_runtime.defer():
        await click(r, "Продолжить", menu)
    try:
        await asyncio.wait_for(answered.wait(), 5)
        assert len(results(r)) == 1
    finally:
        await request_runtime.shutdown()
    r.start()
    mount(r)
    mock.reset_mock()
    mock.side_effect = original
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "Вернуться")
    mock.assert_not_awaited()
    header = latest(r, "Продолжить незавершённые")
    assert lisa_mode.change(True, 0, r.room.chat)
    await click(r, "Продолжить незавершённые", header)
    assert mock.await_count == 4
    assert [v.state for v in current(r).selection.variants] == ["ready"] * 3
    assert all(v.wartime is False for v in current(r).selection.variants)
    assert len(r.rows()) == 1


async def test_late_results_do_not_reset_input_or_confirmation(rig, monkeypatch):
    r = rig
    await r.active()
    gates = [asyncio.Event() for _ in range(12)]
    started = [asyncio.Event() for _ in gates]
    indices = iter(range(12))
    running = 0

    async def generate(task, data, temperature):
        nonlocal running
        if task == "lisa_choose":
            return Completion('{"mask":"plain"}', "stub")
        i = next(indices)
        started[i].set()
        running += 1
        try:
            await gates[i].wait()
        finally:
            running -= 1
        return Completion(json.dumps(dict(text=f"Текст {i}", mood="тихо")), "stub")

    monkeypatch.setattr(llm, "_completion", AsyncMock(side_effect=generate))
    menu = await counts(r, [0] * 12)
    with request_runtime.defer():
        await click(r, "Продолжить", menu)
    runner = r.service.publisher.book.selections[current(r).id]
    try:
        await asyncio.wait_for(started[1].wait(), 5)
        assert running == 2 and not started[2].is_set()
        for i in range(4):
            gates[i].set()
            await asyncio.wait_for(started[i + 2].wait(), 5)
        old = await click(r, "Выбрать", results(r)[2])
        edit = await click(r, "Править текст", old)
        gates[4].set()
        await asyncio.wait_for(started[6].wait(), 5)
        preview = await private(r, "Выбрана моя версия", edit)
        gates[5].set()
        await asyncio.wait_for(started[7].wait(), 5)
        await click(r, "Отправить", preview)
        await asyncio.gather(runner.task, return_exceptions=True)
        assert running == 0 and len(results(r)) == 6
        assert r.rows()[-1]["text"] == "Выбрана моя версия"
        assert not started[8].is_set() and not r.service.publisher.book.selections
    finally:
        await request_runtime.shutdown()
