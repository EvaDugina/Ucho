"""Переходы при рестарте между приёмом, генерацией и подтверждением."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from mvp_harness import call_info, dispatcher, rawstate
from test_admin_expansion import rig as rig_fixture
from test_delegates import EDITOR, grant
from test_groups import CHAT, OWNER
from test_mvp_telegram import attach
from test_owner import click, mount, private
from test_preflight_boundaries import backlog, dm, drain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import recovery, session_log
from bot import request_runtime as rr
from bot.owner.war import input_path, pending_input
from bot.repositories import request_state as journal
from bot.services import apples, private_delivery
from bot.services import dialogue_pause as pause

tg = tg_fixture
rig = rig_fixture
pytestmark = pytest.mark.asyncio


@pytest.fixture
def calls(monkeypatch):
    f = AsyncMock(return_value={"mask": "plain", "text": "Один ответ"})
    monkeypatch.setattr(apples, "generate", f)
    return f


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "missing_lf",
        "spaces",
        "crlf",
        "duplicate_mid",
        "live_list",
        "live_two",
        "empty_text",
        "slash",
        "wrong_ts",
        "bad_role",
        "two_files",
        "wrong_question",
        "foreign_bot",
        "old_reply",
        "wrong_sources",
    ],
)
async def test_restart_between_pages(tg, calls, fault):
    one = dm(tg.uid, 700, "Альфа")
    two = dm(tg.uid, 701, "Бета")
    tg.bot.get_updates = AsyncMock(side_effect=[[one, two], TimeoutError()])
    assert not await recovery.process_offline_backlog(tg.bot, dispatcher(tg))
    state = journal.load_state()
    rec = journal.bot_state(state, tg.bot.id)
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    rows = [json.loads(row) for row in path.read_text().splitlines()]
    first = rows[0]
    if fault == "duplicate_mid":
        first["telegram_message_id"] = 701
    if fault == "empty_text":
        first["text"] = "  "
    if fault == "wrong_ts":
        first["ts"] = "zzz"
    if fault == "bad_role":
        first["metadata"]["reply"] = {"role": "stranger", "text": "X"}
    if fault == "slash":
        first["text"] = "/war Аргумент"
    if fault == "live_list":
        rec["backlog"]["live"] = ["yes"]
    if fault == "live_two":
        rec["backlog"]["live"] = True
    if fault == "wrong_sources":
        rec["sources"] = {"reaction": ["history", False]}
    if fault == "wrong_question":
        first["metadata"].update(ask_event_id="Q", reply={"text": "A", "role": "user"})
    if fault == "foreign_bot":
        first["telegram_bot_id"] = tg.bot.id + 1
    if fault == "old_reply":
        first["metadata"]["reply"] = {"role": "user", "text": "Обычная цитата"}
    journal.save_state(state)
    end = {"spaces": "  ", "crlf": "\r\n", "missing_lf": ""}.get(fault, "\n")
    path.write_bytes(("\n".join(json.dumps(e, ensure_ascii=False) for e in rows) + end).encode())
    if fault == "two_files":
        path.with_name("20000101T010000_" + path.name.split("_", 1)[1]).write_bytes(
            path.read_bytes()
        )
    await backlog(tg, [one, two, dm(tg.uid, 702, "Гамма"), dm(tg.uid + 9, 811, "/ask")])
    assert call_info(tg).count("Я вернулась.") == 1
    if fault in {"none", "missing_lf", "spaces", "crlf", "old_reply"}:
        assert not pause.paused(tg.bot.id, tg.uid)
        assert calls.await_count == 1
        content = calls.await_args.kwargs["text"]
        assert all(content.count(v) == 1 for v in ("Альфа", "Бета", "Гамма"))
        assert not rawstate(tg).get("returns")
    else:
        assert pause.paused(tg.bot.id, tg.uid) and calls.await_count == 0
        assert (pause.folder(tg.bot.id, tg.uid) / "input-702.json").is_file()


@pytest.mark.parametrize(
    "action", ["same", "different", "twice", "removed", "legacy", "global", "war", "new"]
)
async def test_publication_after_reopening(rig, action):
    r = rig
    await r.active()
    g = grant(r, role="admin", options={"war": True})
    directory = r.service.directory
    item = r.service.publisher.book.create([r.room], grant=g)
    item.frozen = True
    item.mode = "war" if action == "war" else "free"
    target = item.recipients[0]
    if action != "legacy":
        target["rights"] = g.publication_rights(CHAT)
    for i in range(2 if action == "twice" else 1):
        if action == "removed":
            assert directory.change(g, existing=True, remove=True)
            assert directory.change(g)
        elif action == "global":
            g.role = "observer"
            assert directory.change(g, existing=True)
            g.role = "admin"
            assert directory.change(g, existing=True)
        else:
            key = {"different": "submit", "war": "war"}.get(action, "publish")
            g.options[key] = False
            assert directory.change(g, existing=True)
            g.options[key] = True
            assert directory.change(g, existing=True)
    current = directory.get(EDITOR)
    assert current.allows("publish", CHAT)
    if action == "new":
        target["rights"] = current.publication_rights(CHAT)
    assert current.permits_target(item, "publish", target) == (action in {"different", "new"})


@pytest.mark.parametrize("step", ["source", "dialogue"])
async def test_reopen_empty_war(rig, monkeypatch, step):
    r = rig
    await rr.shutdown()
    attach(r, monkeypatch)
    await private(r, "/news")
    await click(r, "Прислать свою")
    state = pending_input(r.bot.id, OWNER)
    old = state["key"]
    state.update(
        step=step, origin=2112, material={"source": ["", "Тест", ""], "message": {"text": None}}
    )
    input_path(r.bot.id, OWNER).write_text(json.dumps(state))
    mount(r)
    attach(r, monkeypatch)
    r.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(r.bot, r.dp)
    await drain()
    updated = pending_input(r.bot.id, OWNER)
    assert updated["step"] == "source" and not updated["material"] and updated["key"] != old
    await click(r, "Отмена")
    assert not pending_input(r.bot.id, OWNER)


@pytest.mark.parametrize(
    "scenario", ["timer", "exhausted", "ambiguous", "new", "paused", "two_timers"]
)
async def test_retry_question(tg, calls, scenario):
    asks = []
    sends = []

    async def send(bot, method, **kw):
        if isinstance(method, SendMessage):
            if method.text == "Один ответ":
                sends.append(method)
                if len(sends) == 1:
                    raise TimeoutError
            if method.text == private_delivery.ASK:
                asks.append(method)
                if len(asks) == 1 or scenario == "exhausted":
                    raise TelegramRetryAfter(method=method, message="rate", retry_after=1)
                if scenario == "ambiguous":
                    raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = send
    await tg.feed({"message_id": 830, "text": "Письмо"})
    if scenario == "two_timers":
        await private_delivery.clarify(tg.bot)
    if scenario == "new":
        await tg.feed({"message_id": 831, "text": "Второе"})
    if scenario == "paused":
        pause.hold(tg.bot, tg.uid)
    await asyncio.sleep(1.15)
    await rr.shutdown()
    await backlog(tg, [])
    assert len(sends) == calls.await_count == 1 + int(scenario == "new")
    assert len(asks) == (1 if scenario in {"new", "paused"} else 2)
    if scenario == "paused":
        assert await pause.reopen(tg.bot, tg.uid)
        await drain()
        assert len(asks) == 2
    if scenario not in {"new", "exhausted", "ambiguous"}:
        assert private_delivery.current(tg.bot.id)["prompt"]
    assert not private_delivery.current(tg.bot.id).get("question_retry_at")


@pytest.mark.parametrize("form", ["current", "unclaimed", "claimed"])
async def test_pending_appointment_upgrade(rig, form):
    from bot.owner.access import Grant

    directory = rig.service.directory
    entry = Grant(0 if form == "unclaimed" else EDITOR, "Кандидат", "editor")
    key = directory.invite(entry)
    if form != "current":
        value = json.loads(entry.dump())
        value.pop("publication_versions", None)
        with directory.book.db() as db:
            db.execute(
                "UPDATE nominations SET data=? WHERE id=?",
                (json.dumps(value, ensure_ascii=False), key),
            )
    if form == "unclaimed":
        assert directory.claim(key, EDITOR, "Автор")
    pending = directory.pending()[key]
    assert directory.change(pending, invite=key)
    assert not directory.change(pending, invite=key)
    assert directory.get(EDITOR)


@pytest.mark.parametrize(
    "fault",
    ["none", "bad_text", "changed_mid", "changed_role", "reference", "invalid_link", "old_bot"],
)
async def test_orphan_write_on_empty_restart(tg, calls, monkeypatch, fault):
    from bot.errors import VaultError
    from bot.services import returns

    append = session_log.append_required

    def fail(**data):
        append(**data)
        raise VaultError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(session_log, "append_required", fail)
        with pytest.raises(VaultError):
            returns.collect(tg.bot, dm(tg.uid, 1548, "Запись").message.as_(tg.bot))
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    row = json.loads(path.read_text())
    if fault == "bad_text":
        row["text"] = "/ask Секрет"
    if fault == "changed_mid":
        row["telegram_message_id"] = 1549
    if fault == "changed_role":
        row["role"] = "assistant"
    if fault == "reference":
        row["event_id"] = "wrong:000001"
    if fault == "invalid_link":
        row["session_id"] = "other"
    if fault == "old_bot":
        row["telegram_bot_id"] = tg.bot.id + 1
    path.write_text(json.dumps(row) + "\n")
    await backlog(tg, [])
    assert calls.await_count == int(fault == "none")
    assert pause.paused(tg.bot.id, tg.uid) == (fault != "none")
    if fault != "none":
        assert rawstate(tg)["backlog"]["writing"] == 1548
    else:
        assert "message:1548" in rawstate(tg)["seen"]


@pytest.mark.parametrize("change", ["no", "expire", "step", "source_type", "wrong_telegram"])
async def test_question_pending_and_invalidation(tg, calls, change):
    checks = []

    async def send(bot, method, **kw):
        if isinstance(method, SendMessage):
            if method.text == "Один ответ":
                raise TimeoutError
            if method.text == private_delivery.ASK:
                checks.append(method)
                if len(checks) == 1:
                    raise TelegramRetryAfter(method=method, message="rate", retry_after=45)
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = send
    await tg.feed({"message_id": 556, "text": "Раз"})
    await rr.shutdown()
    state = journal.load_state()
    letter = journal.bot_state(state, tg.bot.id)["latest"]["delivery"]
    if change == "expire":
        letter["question_retry_at"] = 1
    if change == "step":
        letter["status"] = "resend_requested"
    if change == "source_type":
        letter["question_retry_at"] = True
    if change == "wrong_telegram":
        letter["bot"] += 1
    journal.save_state(state)
    await backlog(tg, [])
    await rr.shutdown()
    assert pause.paused(tg.bot.id, tg.uid) == (change not in {"no", "expire"})
    assert len(checks) == 1 + int(change == "expire")
    assert calls.await_count == 1


@pytest.mark.parametrize("delay", [0, 1, 2, 3])
async def test_mixed_periods_and_replay(tg, calls, delay):
    pages = [
        [dm(tg.uid, 701, "A1"), dm(tg.uid, 702, "/war НеБрать")],
        [dm(tg.uid, 703, "A2"), dm(tg.uid, 704, "/ask НеБрать")],
        [dm(tg.uid, 705, "A3")],
    ]
    if delay:
        tg.bot.get_updates = AsyncMock(side_effect=pages[:delay] + [TimeoutError()])
        assert not await recovery.process_offline_backlog(tg.bot, dispatcher(tg))
        await rr.shutdown()
    tg.bot.get_updates = AsyncMock(side_effect=pages + [[]])
    assert await recovery.process_offline_backlog(tg.bot, dispatcher(tg))
    await drain()
    await rr.shutdown()
    await backlog(tg, sum(pages, []))
    assert calls.await_count == 1
    text = calls.await_args.kwargs["text"]
    assert all(text.count(word) == 1 for word in ("A1", "A2", "A3"))
    assert text.index("A1") < text.index("A2") < text.index("A3")
    assert "НеБрать" not in str(calls.await_args)
    assert not rawstate(tg).get("returns")


@pytest.mark.parametrize(
    "damage",
    [
        "intact",
        "broken",
        "id",
        "uid_scope",
        "missing_ts",
        "empty",
        "caption",
        "unreadable",
        "repeat",
        "before",
    ],
)
async def test_cut_during_live_append(tg, calls, monkeypatch, damage):
    from bot.errors import VaultError

    source = dm(tg.uid, 8991, "Письмо")
    original = session_log.append_required

    def stop(**kw):
        if damage != "before":
            original(**kw)
        raise VaultError("прервано")

    with monkeypatch.context() as m:
        m.setattr(session_log, "append_required", stop)
        with pytest.raises(VaultError):
            await dispatcher(tg)._process_update(tg.bot, source)
    await rr.shutdown()
    if damage != "before":
        (path,) = session_log._sessions_dir().glob("*.jsonl")
        row = json.loads(path.read_text())
        if damage == "id":
            row["telegram_message_id"] = 8990
        if damage == "uid_scope":
            row["telegram_bot_id"] = tg.bot.id + 1
        if damage == "missing_ts":
            row.pop("ts")
        if damage == "caption":
            row["metadata"]["reply"] = {"text": False}
        if damage == "empty":
            row["text"] = " "
        path.write_bytes(
            b"{"
            if damage == "broken"
            else b"\xd0"
            if damage == "unreadable"
            else json.dumps(row).encode()
        )
    replay = damage in {"before", "repeat"}
    await backlog(tg, ([source] if replay else []) + [dm(tg.uid, 8992, "Вдогонку")])
    await rr.shutdown()
    await backlog(tg, [])
    if damage in ("intact", "repeat", "before"):
        assert calls.await_count == 1
        words = calls.await_args.kwargs["text"]
        assert words.count("Письмо") == words.count("Вдогонку") == 1
    else:
        assert not calls.await_count and pause.paused(tg.bot.id, tg.uid)
        assert (pause.folder(tg.bot.id, tg.uid) / "input-8992.json").is_file()


@pytest.mark.parametrize(
    "state", ["old_ambiguous", "old_ordinary", "old_command", "new_ordinary", "new_command"]
)
async def test_resume_saved_quotation(tg, calls, state):
    from aiogram.types import TextQuote

    command = state.endswith("command") or state.endswith("ambiguous")
    parent = dm(tg.uid, 640, ("/war" if command else "Тема") + " Вложение").message
    reply = dm(tg.uid, 641, "Ответ", parent).message
    reply = reply.model_copy(
        update={"quote": TextQuote(text="Вложение", position=5, is_manual=True)}
    )
    pause.hold(tg.bot, tg.uid, reply)
    path = pause.folder(tg.bot.id, tg.uid) / "input-641.json"
    if state.startswith("old"):
        content = json.loads(path.read_text())
        content["quote"] = {"text": "Вложение", "position": 5, "is_manual": True}
        if state == "old_ambiguous":
            content["reply_to_message"].pop("text", None)
        else:
            content["reply_to_message"]["text"] = parent.text
        path.write_text(json.dumps(content))
    assert await pause.reopen(tg.bot, tg.uid)
    await drain()
    assert calls.await_count == 1
    assert ("Вложение" in str(calls.await_args)) == (not command)
    assert ("Вложение" in str(session_log.iter_events())) == (not command)


@pytest.mark.parametrize("parts", [1, 2, 3])
@pytest.mark.parametrize("history", ["erased", "no_lf", "valid", "repeated"])
async def test_last_receipt_before_replay(tg, calls, parts, history, old_dialogue_marks):
    long_text = "Текст." * (50 + (parts - 1) * 670)
    calls.return_value = {"mask": "plain", "text": long_text,
                          "spans": [dict(type="spoiler", text=long_text[6:])]}
    await tg.feed({"message_id": 8101, "text": "Раз"})
    old_dialogue_marks.undo()
    await rr.shutdown()
    letter = private_delivery.current(tg.bot.id)
    assert len(letter["ids"]) == parts
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    data = path.read_bytes()
    if history in ("erased", "no_lf"):
        path.write_bytes(data.split(b"\n")[0] + (b"\n" if history == "erased" else b""))
    if history == "repeated":
        path.write_bytes(data + data.split(b"\n")[1] + b"\n")
    before = len(call_info(tg))
    await backlog(tg, [])
    await rr.shutdown()
    await backlog(tg, [])
    assert pause.paused(tg.bot.id, tg.uid) == (history == "repeated")
    assert len(call_info(tg)) == before
    if history != "repeated":
        saved = [e for e in session_log.iter_events() if e["role"] == "assistant"]
        assert len(saved) == 1 and saved[0]["text"] == long_text
        assert saved[0]["metadata"]["entities"] == letter["metadata"]["entities"]
        assert len(letter["part_entities"]) == parts
        assert (
            saved[0].get("telegram_message_ids", [saved[0]["telegram_message_id"]]) == letter["ids"]
        )


@pytest.mark.parametrize("when", ["direct", "offline", "paused", "old", "ordinary", "assistant"])
async def test_no_implicit_command_lookup(tg, calls, when):
    text = "Материал" if when in ("ordinary", "assistant") else "/war Материал"
    session_log.append_required(
        session_id="past",
        role="assistant" if when == "assistant" else "user",
        kind="note" if when in ("ordinary", "assistant") else "war",
        message_id=721,
        text="Материал",
    )
    parent = dm(tg.uid, 721, text).message
    child = dm(tg.uid, 722, "Дальше", parent)
    if when == "direct":
        await dispatcher(tg)._process_update(tg.bot, child)
        await drain()
    elif when in ("old", "paused"):
        pause.hold(tg.bot, tg.uid, child.message)
        if when == "old":
            p = pause.folder(tg.bot.id, tg.uid) / "input-722.json"
            content = json.loads(p.read_text())
            content["reply_to_message"].pop("text", None)
            p.write_text(json.dumps(content))
        assert await pause.reopen(tg.bot, tg.uid)
        await drain()
    else:
        await backlog(tg, [child])
    assert calls.await_count == 1
    assert ("Материал" in str(calls.await_args)) == (when in ("ordinary", "assistant"))


@pytest.mark.parametrize("phase", ["due", "later", "reopen", "new", "none"])
async def test_repaired_receipt_supersedes_question(tg, calls, phase):
    await tg.feed({"message_id": 5501, "text": "Реплика"})
    await rr.shutdown()
    state = journal.load_state()
    receipt = journal.bot_state(state, tg.bot.id)["latest"]["delivery"]
    confirmed = receipt["ids"][:]
    receipt.update(status="unknown", ids=[], index=0, recorded=False)
    if phase != "none":
        receipt["question_retry_at"] = 1 if phase == "due" else 4000000000
    journal.save_state(state)
    if phase == "reopen":
        pause.hold(tg.bot, tg.uid)
        assert await pause.reopen(tg.bot, tg.uid)
        await drain()
    elif phase == "new":
        await backlog(tg, [dm(tg.uid, 5502, "Следующая")])
    else:
        await backlog(tg, [])
    await rr.shutdown()
    await backlog(tg, [])
    assert not pause.paused(tg.bot.id, tg.uid)
    saved = private_delivery.current(tg.bot.id)
    assert saved["status"] == "sent" and saved.get("recorded") and "question_retry_at" not in saved
    assert not {private_delivery.ASK, private_delivery.MORE}.intersection(call_info(tg))
    if phase != "new":
        assert saved["ids"] == confirmed
    assert calls.await_count == 1 + int(phase == "new")
