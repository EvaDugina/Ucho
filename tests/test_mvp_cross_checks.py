"""Сочетания сбоев, найденные при повторной проверке после основных исправлений."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from mvp_harness import call_info, dispatcher, press_as
from test_admin_expansion import rig as rig_fixture
from test_apples import CHOSEN, POEM, REACTION
from test_groups import CHAT
from test_mvp_telegram import attach
from test_preflight_boundaries import backlog, dm, uncertain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import recovery, session, session_log, users
from bot import request_runtime as rr
from bot.errors import VaultError
from bot.repositories import request_state as journal
from bot.services import apples, returns
from bot.services import dialogue_pause as pause
from bot.services import private_delivery as delivery

tg = tg_fixture
rig = rig_fixture
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("change", ["bot", "role", "session", "ids", "source", "duplicate", "legacy_ids"])
async def test_manual_check_never_overwrites_conflict(tg, stub_completion, change):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    await tg.feed({"text": "Вопрос", "message_id": 41})
    await rr.shutdown()
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    answer = rows[-1]
    if change == "bot":
        answer["telegram_bot_id"] += 1
    if change == "role":
        answer["role"] = "user"
    if change == "session":
        answer["session_id"] = "other"
    if change in {"ids", "legacy_ids"}:
        answer["telegram_message_id"] += 1
        if change == "legacy_ids":
            answer["metadata"].pop("delivery_request", None)
    if change == "source":
        rows.pop(0)
    if change == "duplicate":
        rows.append(answer)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    original = path.read_bytes()
    pause.hold(tg.bot, tg.uid)
    try:
        success = await pause.reopen(tg.bot, tg.uid)
    except pause.STATE_ERRORS:
        success = False
    assert not success and pause.paused(tg.bot.id, tg.uid)
    assert path.read_bytes() == original


@pytest.mark.parametrize("legacy", [True, False])
async def test_receipt_recovers_from_raw_without_prompt(tg, stub_completion, legacy):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    await tg.feed("Вход")
    await rr.shutdown()
    if legacy:
        (path,) = session_log._sessions_dir().glob("*.jsonl")
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[-1]["metadata"].pop("delivery_request", None)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    state = journal.load_state()
    letter = journal.bot_state(state, tg.bot.id)["latest"]["delivery"]
    ids = letter["ids"]
    letter.update(ids=[], index=0, status="sending", recorded=False)
    journal.save_state(state)
    before = list(tg.calls)
    for _ in range(2):
        await backlog(tg, [])
    assert delivery.current(tg.bot.id)["ids"] == ids
    assert tg.calls == before


@pytest.mark.parametrize("resend", [False, True])
async def test_two_store_errors_after_confirmation(tg, monkeypatch, stub_completion, resend):
    if resend:
        parent = await uncertain(tg, stub_completion)
    else:
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    original = journal.save_state
    hits = []

    def refuse(state, **kw):
        item = state["bots"].get(str(tg.bot.id), {}).get("latest", {}).get("delivery", {})
        if item.get("status") == "sent" and len(hits) < 2:
            hits.append(True)
            raise OSError("двойной отказ")
        return original(state, **kw)

    monkeypatch.setattr(journal, "save_state", refuse)
    try:
        if resend:
            await dispatcher(tg)._process_update(tg.bot, dm(tg.uid, 2100, "да", parent))
        else:
            await tg.feed("Вход")
    except OSError:
        pass
    assert len(hits) == 2
    await rr.shutdown()
    await backlog(tg, [])
    await backlog(tg, [])
    assert delivery.current(tg.bot.id)["status"] == "sent"
    assert call_info(tg).count(REACTION["text"]) == 1
    assert sum(delivery.CHOICES in t for t in call_info(tg)) == int(resend)
    assert len([r for r in session_log.iter_events() if r["role"] == "assistant"]) == 1


async def test_interrupted_input_and_broken_unrelated_file(tg, monkeypatch):
    msg = dm(tg.uid, 31, "Вопрос")
    append = session_log.append_required

    def fail(**kw):
        append(**kw)
        raise VaultError("обрыв после записи")

    with monkeypatch.context() as patch:
        patch.setattr(session_log, "append_required", fail)
        with pytest.raises(VaultError):
            await dispatcher(tg)._process_update(tg.bot, msg)
    await rr.shutdown()
    session.activate(None)
    (session_log._sessions_dir() / "old.jsonl").write_bytes(b'{"text":"\xd0')
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"mask": "plain", "text": "Ответ"}))
    await backlog(tg, [msg, dm(tg.uid + 1, 32, "/admin")])
    assert call_info(tg).count("Я вернулась.") == 1
    assert call_info(tg).count("Ответ") == 1
    assert sum(e["role"] == "user" for e in session_log.iter_events()) == 1


@pytest.mark.parametrize("status", ["sending", "resending", "resend_unknown"])
async def test_unasked_question_expires_on_new_input(tg, monkeypatch, stub_completion, status):
    await uncertain(tg, stub_completion)
    state = journal.load_state()
    record = journal.bot_state(state, tg.bot.id)
    letter = record["latest"]["delivery"]
    letter.pop("prompt")
    record.pop("delivery_prompt")
    letter["status"] = status
    journal.save_state(state)
    tg.calls.clear()
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"mask": "plain", "text": "Новый"}))
    await backlog(tg, [dm(tg.uid, 2110, "Свежая реплика")])
    assert call_info(tg) == ["Новый"]


async def test_incident_repeated_damage_is_deduplicated(rig):
    uid = 307
    pause.hold(rig.bot, uid)
    folder = pause.folder(rig.bot.id, uid)
    marker = folder / "incident.json"
    marker.write_bytes(b"{")
    for _ in range(2):
        for number in (10, 11, 10):
            pause.hold(rig.bot, uid, dm(uid, number, "Сохранить").message)
    with rig.book.db() as db:
        notices = db.execute("SELECT data FROM queue WHERE key LIKE 'pause:%'").fetchall()
    assert len(notices) == 1 and "Сохранить" not in str(notices[0][0])
    assert marker.read_bytes() == b"{" and len(list(folder.glob("input-*.json"))) == 2


async def test_pause_revoke_requires_own_active_panel(rig, monkeypatch):
    attach(rig, monkeypatch)
    await rig.active()
    panel = await rig.agree(uid=2)
    pause.hold(rig.bot, 2)
    await press_as(rig, panel, 3)
    assert "2" in rig.store.load(CHAT).grants
    await press_as(rig, panel, 2)
    await press_as(rig, panel, 2)
    assert "2" not in rig.store.load(CHAT).grants


@pytest.mark.parametrize("second_failure", [False, True])
async def test_notice_retry_without_restart_does_not_loop(tg, second_failure):
    attempts = []

    async def send(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.chat_id == tg.uid:
            attempts.append(method.text)
            if len(attempts) == 1 or second_failure:
                raise TelegramRetryAfter(method=method, message="busy", retry_after=1)
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = send
    await backlog(tg, [dm(tg.uid, 80, "/waiting"), dm(tg.uid + 1, 81, "/war")])
    assert [m.chat_id for m in tg.calls] == [tg.uid + 1]
    await asyncio.wait_for(asyncio.gather(*list(rr._background)), 5)
    await backlog(tg, [])
    assert attempts == ["Я вернулась."] * 2
    assert not journal.bot_state(journal.load_state(), tg.bot.id).get("return_notices")


@pytest.mark.parametrize("damage", ["source_type", "mode_type", "missing_source", "empty_id", "index_flag", "missing_role"])
async def test_corrupt_delivery_isolated_before_next_input(tg, stub_completion, damage):
    await uncertain(tg, stub_completion)
    state = journal.load_state()
    letter = journal.bot_state(state, tg.bot.id)["latest"]["delivery"]
    if damage == "source_type":
        letter["metadata"]["answer_to"] = {"bogus": 1}
    if damage == "mode_type":
        letter["metadata"]["mode"] = ["reaction"]
    if damage == "missing_source":
        letter["metadata"].pop("answer_to")
    if damage == "empty_id":
        letter.update(status="sent", index=1, ids=[0])
    if damage == "index_flag":
        letter["index"] = False
    if damage == "missing_role":
        letter["kind"] = []
    journal.save_state(state)
    await backlog(tg, [dm(tg.uid, 2400, "Сохранить"), dm(tg.uid + 1, 2401, "/pebble")])
    assert (pause.folder(tg.bot.id, tg.uid) / "input-2400.json").is_file()
    assert any(m.chat_id == tg.uid + 1 and m.text == "Я вернулась." for m in tg.calls)


@pytest.mark.parametrize("broken", ["duplicate", "empty_id", "mixed_session"])
async def test_broken_queued_event_stays_paused(tg, monkeypatch, broken):
    msg = dm(tg.uid, 123, "Проверка")
    tg.bot.get_updates = AsyncMock(side_effect=[[msg], TimeoutError()])
    assert not await recovery.process_offline_backlog(tg.bot, dispatcher(tg))
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    event = json.loads(path.read_text())
    if broken == "duplicate":
        path.write_text(path.read_text() + path.read_text())
    elif broken == "empty_id":
        event["telegram_message_id"] = 0
        path.write_text(json.dumps(event) + "\n")
    else:
        event["session_id"] = "other"
        path.write_text(json.dumps(event) + "\n")
    generate = AsyncMock(return_value={"mask": "plain", "text": "Ответ"})
    monkeypatch.setattr(apples, "generate", generate)
    await backlog(tg, [dm(tg.uid, 124, "Ещё"), dm(tg.uid + 2, 125, "/war")])
    assert pause.paused(tg.bot.id, tg.uid) and not generate.await_count
    assert (pause.folder(tg.bot.id, tg.uid) / "input-124.json").is_file()
    assert any(m.chat_id == tg.uid + 2 and m.text == "Я вернулась." for m in tg.calls)


async def test_malformed_waiting_isolated_online(rig, monkeypatch):
    from test_groups import OWNER
    from test_mvp_telegram import dm as admin_update

    from bot import userctx

    attach(rig, monkeypatch)
    root = userctx.root_for(OWNER) / ".ucho"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"waiting-input-{rig.bot.id}-321.json"
    path.write_text("{")
    model = AsyncMock(return_value={"mask": "plain", "text": "Ответ"})
    monkeypatch.setattr(apples, "generate", model)
    await dispatcher(rig)._process_update(rig.bot, admin_update(322, "Вход"))
    await asyncio.gather(*(r.task for r in list(rr._active.values())))
    assert not model.await_count
    assert (pause.folder(rig.bot.id, OWNER) / "input-322.json").is_file()
    assert path.read_text() == "{"


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("fault", ["conflict", "invalid_list", "zero"])
async def test_conflicting_sent_is_paused_before_acceptance(tg, stub_completion, recorded, fault):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    await tg.feed({"text": "Текст", "message_id": 211})
    await rr.shutdown()
    state = journal.load_state()
    letter = journal.bot_state(state, tg.bot.id)["latest"]["delivery"]
    letter["recorded"] = recorded
    if fault == "zero":
        letter.update(status="sending", index=0, ids=[])
    journal.save_state(state)
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if fault == "conflict":
        rows[-1]["text"] += "?"
    elif fault == "zero":
        rows[-1]["telegram_message_id"] = 0
    else:
        rows[-1]["telegram_message_ids"] = False
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    original = path.read_bytes()
    await backlog(tg, [dm(tg.uid, 212, "Сохранить"), dm(tg.uid + 1, 213, "/war")])
    assert (pause.folder(tg.bot.id, tg.uid) / "input-212.json").is_file()
    assert path.read_bytes() == original
    assert any(m.chat_id == tg.uid + 1 and m.text == "Я вернулась." for m in tg.calls)


async def test_incompatible_reaction_with_poem_mode(tg, stub_completion):
    # Смена только режима противоречит сохранённому типу и ссылке на вход.
    parent = await uncertain(tg, stub_completion)
    calls = len(tg.calls)
    letter = delivery.current(tg.bot.id)
    letter["metadata"]["mode"] = "poem"
    assert delivery.save(letter)
    returns.collect(tg.bot, dm(tg.uid, 2116, "да", parent).message.as_(tg.bot))
    assert pause.paused(tg.bot.id, tg.uid)
    assert (pause.folder(tg.bot.id, tg.uid) / "input-2116.json").is_file()
    assert len(tg.calls) == calls


@pytest.mark.parametrize("allowed", [True, False])
async def test_recheck_at_actual_resend(tg, stub_completion, monkeypatch, allowed):
    stub_completion(AsyncMock(side_effect=[CHOSEN, POEM]))

    async def timeout(bot, method, **kw):
        if isinstance(method, SendMessage) and method.text == POEM["text"]:
            raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = timeout
    await tg.feed("/poem")
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls))
    await rr.shutdown()
    tg.bot.session.side_effect = tg.transport
    letter = delivery.current(tg.bot.id)
    assert letter["metadata"]["mode"] == "poem" and letter["kind"] == "miniature"
    assert letter["status"] == "unknown" and letter["prompt"]
    parent = {"message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"}}
    calls = len(tg.calls)
    returns.collect(tg.bot, dm(tg.uid, 2116, "да", parent).message.as_(tg.bot))
    assert delivery.current(tg.bot.id)["status"] == "resend_requested"
    monkeypatch.setattr(users, "is_allowed", lambda uid: allowed)
    await backlog(tg, [])
    await backlog(tg, [])
    assert delivery.permitted(tg.bot, letter) == allowed
    assert len(tg.calls) == calls + int(allowed)
    assert sum(m.text == POEM["text"] for m in tg.calls) == int(allowed)
    assert not pause.paused(tg.bot.id, tg.uid)
