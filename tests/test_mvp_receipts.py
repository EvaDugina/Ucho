"""Личные ответы, досылка, сверка подтверждений и цитаты команд."""

import json
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from aiogram.types import ReplyKeyboardRemove, Update
from mvp_harness import call_info, dispatcher, rawstate
from test_apples import CHOSEN, REACTION
from test_preflight_boundaries import backlog, delivery_tap, dm, drain, uncertain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import request_runtime as rr
from bot import session_log, userctx, users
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


def old_question(tg, parent, question=delivery.ASK):
    return {**parent, "from": {"id": tg.bot.id, "is_bot": True, "first_name": "Лиза"},
            "text": question + " Ответь на это сообщение «да», «дошло» или «нет»."}


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("question", [delivery.ASK, delivery.MORE])
async def test_closed_force_reply_is_removed_once(tg, stub_completion, offline, question):
    parent = old_question(tg, await uncertain(tg, stub_completion, legacy=True), question)
    state = journal.load_state()
    record = journal.bot_state(state, tg.bot.id)
    journal.replace_latest(record, {"id": "message:2100"})
    journal.save_state(state)
    before = len(tg.calls)
    updates = [dm(tg.uid, 2200 + i, text, parent) for i, text in enumerate(("Привет ещё раз", "да"))]
    if offline:
        await backlog(tg, updates)
    else:
        for update in updates:
            await dispatcher(tg)._process_update(tg.bot, update)
    await rr.shutdown()
    await backlog(tg, updates)
    await backlog(tg, [])
    reset, = tg.calls[before:]
    assert reset.text == delivery.LEGACY_CLOSED and reset.chat_id == tg.uid
    assert isinstance(reset.reply_markup, ReplyKeyboardRemove) and reset.disable_notification
    assert not reset.reply_parameters
    assert rawstate(tg)["latest"] == {"id": "message:2100"}
    assert [e["text"] for e in session_log.iter_events()] == ["Привет"]


@pytest.mark.parametrize("offline", [False, True])
async def test_reset_failure_does_not_cancel_resend(tg, stub_completion, offline):
    parent = old_question(tg, await uncertain(tg, stub_completion, legacy=True))
    attempts = []

    async def timeout(bot, method, **kwargs):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, ReplyKeyboardRemove):
            attempts.append(method.text)
            raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = timeout
    update = dm(tg.uid, 2210, "да", parent)
    if offline:
        await backlog(tg, [update])
    else:
        await dispatcher(tg)._process_update(tg.bot, update)
    await backlog(tg, [update])
    assert attempts == [delivery.LEGACY_RESET]
    assert delivery.current(tg.bot.id)["status"] == "sent"
    assert call_info(tg).count(REACTION["text"]) == 1


async def test_closed_inline_question_and_foreign_reply_do_not_reset(tg, stub_completion):
    parent = old_question(tg, await uncertain(tg, stub_completion))
    await dispatcher(tg)._process_update(tg.bot, delivery_tap(tg, 2220, "decline"))
    before = call_info(tg)
    await backlog(tg, [dm(tg.uid, 2221, "да", dict(parent, text=delivery.ASK)),
                       dm(tg.uid, 2222, "да", {**parent, "from": {**parent["from"], "id": tg.bot.id + 1}})])
    assert call_info(tg) == before
    assert delivery.current(tg.bot.id)["status"] == "declined"


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("action,status", [
    ("resend", "sent"), ("received", "confirmed_by_user"), ("decline", "declined"),
])
async def test_guest_decides_by_button_only(tg, monkeypatch, stub_completion, offline, action, status):
    monkeypatch.setattr(users, "is_allowed", lambda uid: False)
    parent = await uncertain(tg, stub_completion)
    before = call_info(tg)
    assert before[-1] == delivery.ASK
    tap = delivery_tap(tg, 2110, action)
    other = delivery_tap(tg, 2111)
    incoming = [dm(tg.uid, 2100 + i, text, parent) for i, text in enumerate(("да", "нет", "дошло", "что"))]
    if offline:
        await backlog(tg, incoming)
    else:
        for update in incoming:
            await dispatcher(tg)._process_update(tg.bot, update)
    assert delivery.current(tg.bot.id)["status"] == "unknown"
    assert call_info(tg) == before
    if offline:
        await backlog(tg, [tap, other])
        await backlog(tg, [tap])
    else:
        for update in (tap, other, tap):
            await dispatcher(tg)._process_update(tg.bot, update)
    assert delivery.current(tg.bot.id)["status"] == status
    sent = [REACTION["text"]] if action == "resend" else []
    assert call_info(tg) == before + sent
    assert [e["text"] for e in session_log.iter_events()] == ["Привет"] + sent
    edits = [c.args[1] for c in tg.bot.session.await_args_list if isinstance(c.args[1], EditMessageReplyMarkup)]
    assert len(edits) == 1 and edits[0].message_id == parent["message_id"] and edits[0].reply_markup is None


async def test_only_current_delivery_button(tg, stub_completion):
    parent = await uncertain(tg, stub_completion)
    before = rawstate(tg)
    sent = call_info(tg)
    data = tg.button("resend")
    mid = parent["message_id"]
    await tg.feed(data, tap=mid + 1)
    await tg.feed(data + "0", tap=mid)
    await tg.feed(data.replace("resend", "unexpected"), tap=mid)
    await tg.feed(data, tap=mid, uid=tg.uid + 1)
    assert not userctx.root_for(tg.uid + 1).exists()
    wrong = delivery_tap(tg, 2111).model_dump(by_alias=True)
    wrong["callback_query"]["message"]["from"]["id"] += 1
    await backlog(tg, [Update.model_validate(wrong)])
    assert rawstate(tg) == before and call_info(tg) == sent


async def test_choice_survives_failed_keyboard_edit(tg, stub_completion, monkeypatch):
    parent = await uncertain(tg, stub_completion)
    before = call_info(tg)
    data = tg.button("resend")
    edit = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(tg.bot, "edit_message_reply_markup", edit)
    await tg.feed(data, tap=parent["message_id"])
    await tg.feed(data, tap=parent["message_id"])
    edit.assert_awaited_once()
    assert call_info(tg) == before + [REACTION["text"]]
    assert delivery.current(tg.bot.id)["status"] == "sent"


@pytest.mark.parametrize("kind", ["normal", "resend"])
@pytest.mark.parametrize("timing", ["none", "before", "after"])
async def test_delivery_store(tg, monkeypatch, stub_completion, kind, timing):
    if kind == "normal":
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    else:
        await uncertain(tg, stub_completion)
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
        await dispatcher(tg)._process_update(tg.bot, delivery_tap(tg, 77))
    monkeypatch.setattr(journal, "save_state", original)
    assert bool(trips) == (timing != "none")
    await rr.shutdown()
    await backlog(tg, [])
    raw = rawstate(tg)["latest"]["delivery"]
    journal.load_state()
    mode = raw["status"]
    rows = [e for e in session_log.iter_events() if e["role"] == "assistant"]
    questions = call_info(tg).count(delivery.ASK)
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
        await dispatcher(tg)._process_update(tg.bot, delivery_tap(tg, 2010))
        await drain()
    recorded = [e["telegram_message_id"] for e in session_log.iter_events() if e.get("role") == "assistant"]
    actual = call_info(tg).count(REACTION["text"])
    assert actual == 1 and len(recorded) == 1


@pytest.mark.parametrize("decision", ["resend", "decline", "received", "что"])
@pytest.mark.parametrize("slot", ["alone", "before", "after"])
async def test_decision_priority(tg, monkeypatch, stub_completion, slot, decision):
    parent = await uncertain(tg, stub_completion, legacy=decision == "что")
    answer = AsyncMock(return_value={"mask": "plain", "text": "Новый ответ"})
    monkeypatch.setattr(apples, "generate", answer)
    prev = len(call_info(tg))
    msgs = [dm(tg.uid, 2021, decision, parent) if decision == "что" else delivery_tap(tg, 2021, decision)]
    if slot == "before":
        msgs.insert(0, dm(tg.uid, 2020, "Свежий запрос"))
    if slot == "after":
        msgs.append(dm(tg.uid, 2022, "Свежий запрос"))
    await backlog(tg, msgs)
    await rr.shutdown()
    await backlog(tg, msgs)
    outgoing = call_info(tg)[prev:]
    repeat = outgoing.count(REACTION["text"])
    ask = outgoing.count(delivery.ASK)
    new = outgoing.count("Новый ответ")
    # Явное решение по уже показанной кнопке не теряется из-за новой реплики.
    assert repeat == int(decision == "resend")
    assert new == int(slot != "alone")
    assert ask == int(slot == "alone" and decision == "что")


@pytest.mark.parametrize("decision", ["resend", "decline", "received"])
@pytest.mark.parametrize("restart", [False, True])
async def test_delivery_after_another_conversation(tg, stub_completion, monkeypatch, decision, restart):
    monkeypatch.setattr(users, "is_allowed", lambda uid: False)
    prompt = await uncertain(tg, stub_completion)
    tap = delivery_tap(tg, 2300, decision)
    late = delivery_tap(tg, 2301)
    stub_completion(AsyncMock(return_value={"items": []}))
    write = AsyncMock(return_value={"mask": "plain", "text": "Следующее письмо"})
    monkeypatch.setattr(apples, "generate", write)
    await tg.feed("Второй вопрос")
    await tg.feed("Третий вопрос")
    before = rawstate(tg)["latest"]
    assert before["delivery"]["status"] == "sent"
    assert call_info(tg)[-2:] == ["Следующее письмо"] * 2
    edits = AsyncMock()
    monkeypatch.setattr(tg.bot, "edit_message_reply_markup", edits)
    if restart:
        await rr.shutdown()
        await backlog(tg, [])
        await backlog(tg, [tap, late])
    else:
        await dispatcher(tg)._process_update(tg.bot, tap)
        await dispatcher(tg)._process_update(tg.bot, late)
    await backlog(tg, [tap])
    assert rawstate(tg)["latest"] == before
    assert not rawstate(tg).get("open_delivery")
    assert not pause.paused(tg.bot.id, tg.uid)
    assert call_info(tg).count(REACTION["text"]) == int(decision == "resend")
    assert write.await_count == 2
    assert edits.await_args_list[0].kwargs == dict(chat_id=tg.uid, message_id=prompt["message_id"], reply_markup=None)
    rows = [r for r in session_log.iter_events() if r["text"] == REACTION["text"]]
    assert len(rows) == int(decision == "resend")
    if rows:
        assert rows[0]["session_id"] != before["delivery"]["session"]


async def test_next_uncertain_letter_replaces_only_old_keyboard(tg, stub_completion, monkeypatch):
    first = await uncertain(tg, stub_completion)
    old = delivery_tap(tg, 2400)
    stub_completion(AsyncMock(return_value={"items": []}))
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"text": "Новое", "mask": "plain"}))

    async def timeout(bot, method, **kw):
        if isinstance(method, SendMessage) and method.text == "Новое":
            raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = timeout
    await tg.feed("Второй вопрос")
    tg.bot.session.side_effect = tg.transport
    active = delivery_tap(tg, 2401)
    mid = active.callback_query.message.message_id
    assert first["message_id"] != mid
    assert not rawstate(tg).get("open_delivery")
    assert any(isinstance(c.args[1], EditMessageReplyMarkup) and c.args[1].message_id == first["message_id"]
               for c in tg.bot.session.await_args_list)
    tg.bot.session.reset_mock()
    await dispatcher(tg)._process_update(tg.bot, old)
    assert [c.args[1].message_id for c in tg.bot.session.await_args_list
            if isinstance(c.args[1], EditMessageReplyMarkup)] == [first["message_id"]]
    await dispatcher(tg)._process_update(tg.bot, active)
    assert call_info(tg) == [delivery.ASK, delivery.ASK, "Новое"]


async def test_delayed_continuation_keeps_latest_buttons(tg, stub_completion, monkeypatch):
    from bot.services.session_messages import split_for_telegram

    text = "Начало " * 620 + "Последняя часть"
    first, last = split_for_telegram(text, as_html=True)
    stub_completion(AsyncMock(return_value={"items": []}))
    result = {"text": "Следующий ответ", "mask": "plain"}
    monkeypatch.setattr(apples, "generate", AsyncMock(side_effect=[dict(result, text=text), result, result]))

    async def lose_last(bot, method, **kw):
        if isinstance(method, SendMessage) and method.text == last:
            raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = lose_last
    await tg.feed("Длинное письмо")
    tg.bot.session.side_effect = tg.transport
    assert call_info(tg) == [first, delivery.MORE]
    tap = delivery_tap(tg, 2450)
    await tg.feed("Другая тема")
    latest_mid = 1000 + len(tg.calls)
    assert delivery.accept_choice(tg.bot, tap.callback_query)
    await rr.shutdown()
    await backlog(tg, [tap])
    assert call_info(tg) == [first, delivery.MORE, result["text"], last]
    await tg.feed(apples.ANOTHER, tap=latest_mid)
    assert call_info(tg)[-1] == result["text"]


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
        await backlog(tg, [delivery_tap(tg, 2029)])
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
    tg.bot.session.side_effect = tg.transport
    await backlog(tg, [delivery_tap(tg, 2029)])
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
