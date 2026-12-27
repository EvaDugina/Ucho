"""Приём и восстановление офлайн-серий, история и изоляция инцидентов."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from mvp_harness import call_info, dispatcher, rawstate
from test_mvp_incidents import startup
from test_preflight_boundaries import backlog, dm, drain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import main, recovery, session, session_log, userctx
from bot import request_runtime as rr
from bot.errors import LLMError
from bot.intake import DurableDispatcher
from bot.repositories import request_state as journal
from bot.services import (
    apples,
    returns,
)
from bot.services import (
    dialogue_pause as pause,
)

tg = tg_fixture
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("content", ["ok", "{", "{}"])
async def test_boot_incident(tg, monkeypatch, content):
    start = startup(tg, monkeypatch)
    uid = tg.uid + 7
    pause.hold(tg.bot, uid)
    path = pause.folder(tg.bot.id, uid) / "incident.json"
    if content != "ok":
        path.write_text(content)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(uid, 80, "Сохранить"), dm(uid + 2, 81, "/pebble")], []])
    await main.run_bot(tg.bot)
    held = (path.parent / "input-80.json").is_file()
    healthy = any(m.chat_id == uid + 2 for m in tg.calls)
    assert held and healthy and start.await_count == 1


@pytest.mark.parametrize("row", ["ok", "truncated", "half_char", "no_metadata", "missing_id"])
@pytest.mark.parametrize("live", [False, True])
async def test_old_raw(tg, monkeypatch, row, live):
    d = session_log._sessions_dir()
    d.mkdir(exist_ok=True, parents=True)
    path = d / session_log.timestamped_filename("old")
    path.write_bytes(
        {
            "ok": b"",
            "truncated": b'{"text":',
            "half_char": b'{"text":"\xd0',
            "no_metadata": json.dumps(
                {
                    "telegram_bot_id": tg.bot.id,
                    "role": "user",
                    "text": "История",
                    "event_id": "old:000001",
                    "kind": "note",
                }
            ).encode(),
            "missing_id": json.dumps(
                {
                    "telegram_bot_id": tg.bot.id,
                    "role": "user",
                    "text": "История",
                    "metadata": {"dialogue": True},
                }
            ).encode(),
        }[row]
    )

    async def answer(*a, **kw):
        return {"mask": "plain", "text": "OK"}

    monkeypatch.setattr(apples, "generate", answer)
    msgs = [dm(tg.uid, 755, "Текст"), dm(tg.uid + 100, 756, "Сосед")]
    if live:
        dp = dispatcher(tg)
        for m in msgs:
            await dp._process_update(tg.bot, m)
            await drain()
    else:
        await backlog(tg, msgs)
    good = any(m.chat_id == tg.uid + 100 and m.text == "OK" for m in tg.calls if isinstance(m, SendMessage))
    own = any(m.chat_id == tg.uid and m.text == "OK" for m in tg.calls if isinstance(m, SendMessage))
    held = (pause.folder(tg.bot.id, tg.uid) / "input-755.json").is_file()
    raw = any("Текст" in p.read_text() for p in d.glob("*.jsonl") if p != path)
    assert good and (own or held or (raw and pause.paused(tg.bot.id, tg.uid)))


@pytest.mark.parametrize("failure", ["none", "retry_after", "timeout"])
async def test_notice(tg, monkeypatch, failure):
    from aiogram.exceptions import TelegramRetryAfter

    attempts = []

    async def retry(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.chat_id == tg.uid:
            attempts.append(method.text)
            if len(attempts) == 1:
                if failure == "retry_after":
                    raise TelegramRetryAfter(method=method, message="retry", retry_after=1)
                if failure == "timeout":
                    raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = retry
    msgs = [dm(tg.uid, 610, "/war Текст"), dm(tg.uid + 1, 611, "/waiting")]
    await backlog(tg, msgs)
    await rr.shutdown()
    await asyncio.sleep(1.05)
    await backlog(tg, [])
    await backlog(tg, msgs)
    sent = [m for m in tg.calls if isinstance(m, SendMessage)]
    own = sum(m.chat_id == tg.uid for m in sent)
    assert len(sent) - own == 1
    if failure != "timeout":
        assert own == 1
    else:
        assert len(attempts) == 1


@pytest.mark.parametrize("replay", ["same", "none", "later"])
async def test_after_append(tg, monkeypatch, replay):
    captured = []

    async def answer(mode, text, **kw):
        captured.append(text)
        return {"mask": "plain", "text": "OK"}

    monkeypatch.setattr(apples, "generate", answer)
    original = journal.save_state

    def write(state, **kw):
        r = state["bots"].get(str(tg.bot.id), {})
        if r.get("backlog", {}).get("messages"):
            raise OSError("before seen")
        return original(state, **kw)

    monkeypatch.setattr(journal, "save_state", write)
    msg = dm(tg.uid, 903, "Первый")
    with pytest.raises(OSError):
        await backlog(tg, [msg])
    monkeypatch.setattr(journal, "save_state", original)
    await rr.shutdown()
    assert [e["text"] for e in session_log.iter_events()] == ["Первый"]
    await backlog(tg, {"same": [msg], "later": [dm(tg.uid, 904, "Второй")], "none": []}[replay])
    assert captured == ["Первый\nВторой" if replay == "later" else "Первый"]


@pytest.mark.parametrize("role", ["owner", "guest"])
@pytest.mark.parametrize("bad", ["valid", "utf8"])
async def test_start_old(tg, monkeypatch, role, bad):
    polling = startup(tg, monkeypatch)
    uid = tg.uid + (1 if role == "guest" else 0)
    with userctx.user_scope(uid):
        d = session_log._sessions_dir()
        d.mkdir(exist_ok=True, parents=True)
        p = d / session_log.timestamped_filename("unrelated")
        p.write_bytes(b'{"text":"\xd0' if bad == "utf8" else b"")
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"mask": "plain", "text": "OK"}))
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(uid, 911, "Вход"), dm(uid + 10, 912, "/war")], []])
    await main.run_bot(tg.bot)
    assert polling.await_count == 1 and any(m.chat_id == uid + 10 for m in tg.calls)


@pytest.mark.parametrize("content", ["ok", "{", "{}"])
async def test_incident_without_traffic(tg, monkeypatch, content):
    start = startup(tg, monkeypatch)
    uid = tg.uid + 7
    pause.hold(tg.bot, uid)
    path = pause.folder(tg.bot.id, uid) / "incident.json"
    if content != "ok":
        path.write_text(content)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(uid + 2, 81, "/pebble")], []])
    await main.run_bot(tg.bot)
    healthy = any(m.chat_id == uid + 2 for m in tg.calls)
    assert healthy and start.await_count == 1


async def test_exhaustive_short(tg, monkeypatch):
    from collections import Counter
    from itertools import product

    patterns = list(product("TCU", repeat=3))
    calls = []

    async def answer(mode, text, **kw):
        calls.append((userctx.current_uid(), text))
        return {"mask": "plain", "text": "OK"}

    monkeypatch.setattr(apples, "generate", answer)
    expected = []
    responses = []
    for turn in range(0, 27, 9):
        events = []
        for i, seq in enumerate(patterns[turn : turn + 9], turn + 1):
            uid = tg.uid + 300 + i
            plain = []
            for k, unit in enumerate(seq):
                value = {"T": f"Текст {i}.{k}", "C": "/war ARG", "U": "/unused ARG"}[unit]
                if unit == "T":
                    plain.append(value)
                events.append(dm(uid, 2200 + len(events) + 30 * turn, value))
            if plain:
                expected.append((uid, "\n".join(plain)))
            responses.append((uid, "OK" if plain else "Я вернулась."))
        tg.bot.get_updates = AsyncMock(side_effect=[events[:11], TimeoutError()])
        assert not await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
        await backlog(tg, events[10:])
        await rr.shutdown()
        await backlog(tg, events)
    real = [(m.chat_id, m.text) for m in tg.calls if isinstance(m, SendMessage) and not m.disable_notification]
    blocks = [m.chat_id for m in tg.calls if isinstance(m, SendMessage) and m.disable_notification]
    assert Counter(blocks) == Counter(uid for uid, _ in expected)
    assert Counter(calls) == Counter(expected)
    assert Counter(real) == Counter(responses)


@pytest.mark.parametrize("phase", ["ok", "last_save_fails", "error", "timeout"])
async def test_recover_live_raw(tg, monkeypatch, phase):
    from bot.errors import VaultError

    original = session_log.append_required
    msg = dm(tg.uid, 421, "Вопрос")

    def fail(**kw):
        original(**kw)
        raise VaultError("after append")

    monkeypatch.setattr(session_log, "append_required", fail)
    with pytest.raises(VaultError):
        await dispatcher(tg)._process_update(tg.bot, msg)
    monkeypatch.setattr(session_log, "append_required", original)
    await rr.shutdown()
    session.activate(None)
    user = [e for e in session_log.iter_events() if e["role"] == "user"]
    assert len(user) == 1
    calls = []

    async def answer(*a, **kw):
        calls.append(1)
        if phase == "error":
            raise LLMError("final", retryable=False)
        return {"mask": "plain", "text": "Ответ"}

    monkeypatch.setattr(apples, "generate", answer)
    hit = []
    old = session.persist_required

    def final_store(**kw):
        if (
            phase == "last_save_fails"
            and not hit
            and not session.get().pending_answer_event_id
            and "Ответ" in call_info(tg)
        ):
            hit.append(1)
            raise OSError("last save")
        return old(**kw)

    monkeypatch.setattr(session, "persist_required", final_store)

    async def lost(bot, method, **kw):
        if isinstance(method, SendMessage) and method.text == "Ответ":
            raise TimeoutError
        return await tg.transport(bot, method, **kw)

    if phase == "timeout":
        tg.bot.session.side_effect = lost
    await backlog(tg, [msg])
    assert bool(hit) == (phase == "last_save_fails")
    monkeypatch.setattr(session, "persist_required", old)
    await rr.shutdown()
    session.activate(None)
    await backlog(tg, [])
    assert not pause.paused(tg.bot.id, tg.uid) and len(calls) == 1 and not rawstate(tg).get("returns")
    if phase in {"last_save_fails", "ok"}:
        assert call_info(tg) == ["Ответ"]


@pytest.mark.parametrize("phase", ["append", "seen"])
@pytest.mark.parametrize("redelivery", [False, True])
async def test_process_exit(tg, monkeypatch, phase, redelivery):
    import os

    # В дочернем процессе используются только синхронные файловые операции.
    # os._exit обходит finally. Родитель продолжает с физическим состоянием тома.
    msg = dm(tg.uid, 661, "Существую")
    outlet = AsyncMock(return_value={"mask": "plain", "text": "OK"})
    monkeypatch.setattr(apples, "generate", outlet)
    child = os.fork()
    if child == 0:
        try:
            orig = journal.save_state

            def write(state, **kw):
                if state["bots"].get(str(tg.bot.id), {}).get("backlog", {}).get("messages"):
                    if phase == "seen":
                        orig(state, **kw)
                    os._exit(72)
                return orig(state, **kw)

            journal.save_state = write
            returns.collect(tg.bot, msg.message.as_(tg.bot))
        finally:
            os._exit(73)
    _, out = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(out) == 72
    rows = [e for e in session_log.iter_events() if e["role"] == "user"]
    assert len(rows) == 1 and rows[0]["text"] == "Существую"
    await backlog(tg, [msg] if redelivery else [])
    await rr.shutdown()
    await backlog(tg, [])
    rows = [e for e in session_log.iter_events() if e["role"] == "user"]
    assert len(rows) == outlet.await_count == 1 and call_info(tg) == ["OK"]
