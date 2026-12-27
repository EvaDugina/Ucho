"""Личные ответы, досылка, сверка подтверждений и цитаты команд."""

import json
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from mvp_harness import call_info, dispatcher, rawstate
from test_apples import CHOSEN, REACTION
from test_preflight_boundaries import backlog, dm, drain, uncertain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import request_runtime as rr
from bot import session_log
from bot.repositories import request_state as journal
from bot.services import (
    apples,
)
from bot.services import (
    dialogue_pause as pause,
)
from bot.services import (
    private_delivery as delivery,
)

tg = tg_fixture
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("kind", ["normal", "resend"])
@pytest.mark.parametrize("timing", ["none", "before", "after"])
async def test_delivery_store(tg, monkeypatch, stub_completion, kind, timing):
    if kind == "normal":
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    else:
        parent = await uncertain(tg, stub_completion)
    original = journal.save_state
    trips = []

    def write(state, **kw):
        record = state["bots"].get(str(tg.bot.id), {})
        letter = record.get("latest", {}).get("delivery", {})
        if letter.get("status") == "sent" and timing != "none" and not trips:
            trips.append(timing)
            if timing == "after":
                original(state, **kw)
            raise OSError("artificial sync failure")
        return original(state, **kw)

    monkeypatch.setattr(journal, "save_state", write)
    if kind == "normal":
        await dispatcher(tg)._process_update(tg.bot, dm(tg.uid, 42, "Сообщение"))
        await drain()
    else:
        await dispatcher(tg)._process_update(tg.bot, dm(tg.uid, 77, "да", parent))
    monkeypatch.setattr(journal, "save_state", original)
    assert bool(trips) == (timing != "none")
    await rr.shutdown()
    await backlog(tg, [])
    raw = rawstate(tg)["latest"]["delivery"]
    journal.load_state()
    mode = raw["status"]
    rows = [e for e in session_log.iter_events() if e["role"] == "assistant"]
    questions = sum(delivery.CHOICES in t for t in call_info(tg))
    assert (
        mode == "sent"
        and len(rows) == 1
        and questions == int(kind == "resend")
        and not pause.paused(tg.bot.id, tg.uid)
    )


@pytest.mark.parametrize("failure", ["clean", "before", "after"])
async def test_reply_after_confirmation(tg, monkeypatch, stub_completion, failure):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    original = journal.save_state
    trips = []

    def write(state, **kw):
        record = state["bots"].get(str(tg.bot.id), {})
        letter = record.get("latest", {}).get("delivery", {})
        if letter.get("status") == "sent" and failure != "clean" and not trips:
            trips.append(failure)
            if failure == "after":
                original(state, **kw)
            raise OSError("artificial sync failure")
        return original(state, **kw)

    monkeypatch.setattr(journal, "save_state", write)
    await dispatcher(tg)._process_update(tg.bot, dm(tg.uid, 41, "Вход"))
    await drain()
    monkeypatch.setattr(journal, "save_state", original)
    assert bool(trips) == (failure != "clean")
    await rr.shutdown()
    await backlog(tg, [])
    letter = delivery.current(tg.bot.id)
    first = [e for e in session_log.iter_events() if e.get("role") == "assistant"]
    assert len(first) == 1 and first[0]["telegram_message_id"]
    if letter.get("prompt"):
        parent = {"message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"}}
        await dispatcher(tg)._process_update(tg.bot, dm(tg.uid, 2010, "да", parent))
        await drain()
    recorded = [e["telegram_message_id"] for e in session_log.iter_events() if e.get("role") == "assistant"]
    actual = call_info(tg).count(REACTION["text"])
    assert actual == 1 and len(recorded) == 1


@pytest.mark.parametrize("decision", ["да", "нет", "дошло", "что"])
@pytest.mark.parametrize("slot", ["alone", "before", "after"])
async def test_decision_priority(tg, monkeypatch, stub_completion, slot, decision):
    parent = await uncertain(tg, stub_completion)
    answer = AsyncMock(return_value={"mask": "plain", "text": "Новый ответ"})
    monkeypatch.setattr(apples, "generate", answer)
    prev = len(tg.calls)
    msgs = [dm(tg.uid, 2021, decision, parent)]
    if slot == "before":
        msgs.insert(0, dm(tg.uid, 2020, "Свежий запрос"))
    if slot == "after":
        msgs.append(dm(tg.uid, 2022, "Свежий запрос"))
    await backlog(tg, msgs)
    await rr.shutdown()
    await backlog(tg, msgs)
    outgoing = call_info(tg)[prev:]
    repeat = outgoing.count(REACTION["text"])
    ask = sum(delivery.CHOICES in t for t in outgoing)
    new = outgoing.count("Новый ответ")
    assert repeat == int(slot == "alone" and decision == "да")
    assert new == int(slot != "alone")
    assert ask == int(slot == "alone" and decision == "что")


@pytest.mark.parametrize("styled", [False, True])
@pytest.mark.parametrize("fault", ["none", "first", "second", "last"])
async def test_delivery_parts(tg, monkeypatch, fault, styled, old_dialogue_marks):
    from bot.services.session_messages import split_for_telegram

    text = "ЧастьА " * 600 + "ЧастьБ " * 600 + "Конец"
    parts = split_for_telegram(text, as_html=True)
    assert len(parts) == 3
    result = {"mask": "plain", "text": text}
    if styled:
        result["spans"] = [{"type": "spoiler", "text": "ЧастьА " * 600}]
    else:
        result["quote"] = {"text": "Письмо"}
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value=result))
    old = journal.save_state
    trips = []

    def save(state, **kw):
        item = state["bots"].get(str(tg.bot.id), {}).get("latest", {}).get("delivery", {})
        if item.get("index") == {"none": -1, "first": 1, "second": 2, "last": 3}[fault] and not trips:
            trips.append(1)
            raise OSError("journal unavailable")
        return old(state, **kw)

    monkeypatch.setattr(journal, "save_state", save)
    await backlog(tg, [dm(tg.uid, 73, "Письмо")])
    old_dialogue_marks.undo()
    monkeypatch.setattr(journal, "save_state", old)
    assert bool(trips) == (fault != "none")
    letter = delivery.current(tg.bot.id)
    assert letter["parts"] == parts
    if styled:
        assert [bool(m) for m in letter["part_entities"]] == [True, True, False]
    ads = [r for r in session_log.iter_events() if r["role"] == "assistant"]
    assert ads and ads[0]["telegram_message_id"]
    if letter.get("prompt"):
        parent = {"message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"}}
        await backlog(tg, [dm(tg.uid, 2029, "да", parent)])
    await rr.shutdown()
    await backlog(tg, [])
    actual = [parts.index(t) + 1 for t in call_info(tg) if t in parts]
    assert actual == [1, 2, 3]
    # Возвращение после отсутствия всегда без цитаты, даже для одной реплики.
    assert all(m.reply_parameters is None for m in tg.calls if isinstance(m, SendMessage) and m.text in parts)


@pytest.mark.parametrize("lost", [0, 1])
async def test_confirm_retry_of_direct_quote(tg, stub_completion, lost):
    from bot.services.session_messages import split_for_telegram

    answer = dict(REACTION, text="Мы здесь. " * 480, quote={"text": "Письмо"})
    stub_completion(AsyncMock(side_effect=[CHOSEN, answer]))
    parts = split_for_telegram(answer["text"], as_html=True)
    assert len(parts) == 2

    async def timeout(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.text == parts[lost]:
            raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = timeout
    await tg.feed({"message_id": 73, "text": "Письмо"})
    await rr.shutdown()
    letter = delivery.current(tg.bot.id)
    assert letter["index"] == lost and letter["status"] == "unknown"
    parent = {"message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"}}
    tg.bot.session.side_effect = tg.transport
    await backlog(tg, [dm(tg.uid, 2029, "да", parent)])
    sent = [m for m in tg.calls if isinstance(m, SendMessage) and m.text in parts]
    assert [m.text for m in sent] == parts
    assert sent[0].reply_parameters.quote == "Письмо" and sent[0].reply_parameters.message_id == 73
    assert sent[1].reply_parameters is None


@pytest.mark.parametrize("status", ["unmodified", "known", "wrong", "lost"])
async def test_reopen_confirmed(tg, stub_completion, status):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    await tg.feed({"message_id": 15, "text": "Оригинал"})
    await rr.shutdown()
    state = journal.load_state()
    letter = state["bots"][str(tg.bot.id)]["latest"]["delivery"]
    assert letter["status"] == "sent" and letter["recorded"]
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    if status == "known":
        letter["recorded"] = False
        journal.save_state(state)
    if status == "wrong":
        rows = [json.loads(s) for s in path.read_text().splitlines()]
        rows[-1]["text"] = "Не совпадает"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if status in {"known", "lost"}:
        path.write_text(path.read_text().splitlines()[0] + "\n")
    pause.hold(tg.bot, tg.uid)
    try:
        ok = await pause.reopen(tg.bot, tg.uid)
    except pause.STATE_ERRORS:
        ok = False
    good = sum(
        e["role"] == "assistant" and e["text"] == REACTION["text"] for e in session_log.iter_events()
    )
    if status == "wrong":
        assert not ok and pause.paused(tg.bot.id, tg.uid)
    else:
        assert ok and not pause.paused(tg.bot.id, tg.uid) and good == 1


@pytest.mark.parametrize("quote", ["whole", "part", "text"])
async def test_command_quote(tg, monkeypatch, quote):
    seen = []

    async def answer(mode, text, **kw):
        seen.append(text)
        return {"mask": "plain", "text": "OK"}

    monkeypatch.setattr(apples, "generate", answer)
    msg = dm(tg.uid, 2601, "/war ARGUMENT" if quote != "text" else "Текст ARGUMENT")
    reply = dm(tg.uid, 2602, "Обычный ответ", msg.message)
    if quote != "whole":
        from aiogram.types import TextQuote

        excerpt = TextQuote(text="ARGUMENT", position=5 if quote == "part" else 6, is_manual=True)
        reply = reply.model_copy(update={"message": reply.message.model_copy(update={"quote": excerpt})})
    await backlog(tg, [msg, reply])
    raw = json.dumps(session_log.iter_events(), ensure_ascii=False)
    assert ("ARGUMENT" in raw) == (quote == "text")
    assert any("ARGUMENT" in s for s in seen) == (quote == "text")
