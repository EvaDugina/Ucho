"""Проверки хранения и общей очереди на временной файловой системе Docker."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from test_apples import CHOSEN, REACTION
from test_apples import tg as tg_fixture

from bot import backup, recovery, session_log, userctx
from bot import request_runtime as rr
from bot.intake import DurableDispatcher
from bot.repositories import request_state as journal
from bot.services import returns

tg = tg_fixture


@pytest.fixture(autouse=True)
def separate_vault(tmp_path, monkeypatch):
    from bot import session

    root = tmp_path / "vault"
    monkeypatch.setattr(userctx, "VAULT_PATH", root)
    monkeypatch.setattr(session, "VAULT_PATH", root)


def msg(uid, mid, text):
    return Update.model_validate(
        {
            "update_id": mid,
            "message": {
                "message_id": mid,
                "text": text,
                "date": 1750000000,
                "chat": {"type": "private", "id": uid},
                "from": {"id": uid, "is_bot": False, "first_name": "A"},
            },
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [100, 1000])
async def test_arrival_during_backup(tg, tmp_path, stub_completion, count):
    source = tmp_path / "dataset"
    source.mkdir()
    for i in range(count):
        (source / f"{i:04d}.jsonl").write_text('{"text":"fixture"}\n')
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    result = []
    t = time.monotonic()

    async def incoming():
        result.append(time.monotonic() - t)
        await tg.feed("Сообщение")
        result.append(time.monotonic() - t)

    job = asyncio.create_task(incoming())
    snap = await backup.create_backup_async(source, tmp_path / "copies")
    elapsed = time.monotonic() - t
    await job
    print(
        "COPY", count, "seconds",
        round(elapsed, 3),
        "queued for",
        round(result[0], 3),
        "finished",
        round(result[1], 3),
    )
    assert result[0] < elapsed
    assert backup.verify_backup(snap.path)
    assert tg.calls[-1].text == REACTION["text"]


@pytest.mark.asyncio
async def test_index_replay_and_bot_scope(tg):
    for i in range(1, 72):
        assert returns.collect(tg.bot, msg(tg.uid, i, "/pebble").message.as_(tg.bot))
    rec = journal.bot_state(journal.load_state(), tg.bot.id)
    assert rec["indexed"] and journal._seen(rec, 1, "message:1")
    assert not journal._seen(rec, 2, "message:1")
    assert returns.collect(tg.bot, msg(tg.uid, 1, "повтор").message.as_(tg.bot))
    assert not session_log.iter_events()
    print("INDEX bots and replay OK")


@pytest.mark.asyncio
async def test_history_roundtrip(tg):
    text = "Первая строка\u2028вторая строка"
    row = session_log.append_required(
        session_id="test", role="user", kind="note", text=text, message_id=16
    )
    assert session_log.find_event(row["event_id"]) == row


@pytest.mark.asyncio
async def test_typographic_line_break_in_offline_letter(tg, stub_completion):
    text = "Письмо\u2028со второй строкой"
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    tg.bot.get_updates = AsyncMock(side_effect=[[msg(tg.uid, 66, text)], [], []])
    outcomes = []
    for _ in range(2):
        try:
            outcomes.append(await recovery.process_offline_backlog(tg.bot, DurableDispatcher()))
            await asyncio.gather(*(r.task for r in list(rr._active.values())))
        except ValueError as exc:
            outcomes.append(type(exc).__name__)
    print("UNICODE offline + restart", outcomes)
    assert outcomes == [True, True] and sum(m.text == REACTION["text"] for m in tg.calls) == 1


@pytest.mark.asyncio
async def test_startup_unrelated_history(tg, stub_completion):
    # Неполная последняя строка в более ранней сессии этого пользователя.
    folder = session_log._sessions_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "old.jsonl").write_text('{"text":"обрыв')
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    tg.bot.get_updates = AsyncMock(side_effect=[[msg(tg.uid, 60, "Новое письмо")], []])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await asyncio.gather(*(r.task for r in list(rr._active.values())))
    assert tg.calls[-1].text == REACTION["text"]


@pytest.mark.asyncio
async def test_isolate_bad_request_file(tg, tmp_path, monkeypatch):
    root = tmp_path / "vault"
    monkeypatch.setattr(userctx, "VAULT_PATH", root)
    corrupt = userctx.root_for(tg.uid) / "_request.json"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_text('{"bots":')
    tg.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    assert corrupt.read_text() == '{"bots":'


@pytest.mark.asyncio
async def test_paused_chat_survives_two_starts(tg, stub_completion):
    from types import SimpleNamespace

    from bot.owner.ledger import Ledger
    from bot.services import dialogue_pause

    book = Ledger(tg.bot.id)
    tg.bot._apple_admin = SimpleNamespace(book=book, runtime=None, ui=SimpleNamespace(store=None))
    corrupt = userctx.user_root() / "_request.json"
    corrupt.write_text('{"bots":')
    healthy = tg.uid + 300
    entries = [msg(tg.uid, 1, "Первое"), msg(tg.uid, 2, "Второе"), msg(healthy, 3, "/pebble")]
    tg.bot.get_updates = AsyncMock(side_effect=[entries, [], entries, [], []])
    model = AsyncMock()
    stub_completion(model)
    dp = DurableDispatcher()
    for _ in range(3):
        assert await recovery.process_offline_backlog(tg.bot, dp)
    assert await dp._process_update(tg.bot, msg(tg.uid, 4, "Живое"))
    model.assert_not_awaited()
    assert [m.chat_id for m in tg.calls] == [healthy]
    assert corrupt.read_text() == '{"bots":'
    folder = dialogue_pause.folder(tg.bot.id, tg.uid)
    assert len(list(folder.glob("input-*.json"))) == 3
    with book.db() as db:
        alerts = db.execute("SELECT data FROM queue WHERE key LIKE 'pause:%'").fetchall()
        assert len(alerts) == 1 and "Первое" not in alerts[0][0]
    assert not session_log.iter_events()


@pytest.mark.asyncio
async def test_no_ack_if_incident_storage_fails(tg, monkeypatch):
    from bot.services import dialogue_pause

    (userctx.user_root() / "_request.json").write_text("{")

    def fail(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(dialogue_pause, "atomic_write_json", fail)
    tg.bot.get_updates = AsyncMock(side_effect=[[msg(tg.uid, 1, "Первое")], []])
    with pytest.raises(OSError):
        await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    assert tg.bot.get_updates.await_count == 1


@pytest.mark.asyncio
async def test_review_and_resume_once(tg, stub_completion):
    from bot.services import dialogue_pause

    state = journal.load_state()
    journal.bot_state(state, tg.bot.id)
    path = userctx.user_root() / "_request.json"
    path.write_text("{")
    dp = DurableDispatcher()
    for mid, text in [(22, "Два"), (21, "Один"), (23, "/war аргументы"), (21, "Один")]:
        assert await dp._process_update(tg.bot, msg(tg.uid, mid, text))
    assert dialogue_pause.paused(tg.bot.id, tg.uid)
    assert not tg.calls
    journal.save_state(state)
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    assert await dialogue_pause.reopen(tg.bot, tg.uid)
    assert not await dialogue_pause.reopen(tg.bot, tg.uid)
    tg.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(tg.bot, dp)
    assert [r["text"] for r in session_log.iter_events() if r["role"] == "user"] == ["Один", "Два"]
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1


@pytest.mark.asyncio
async def test_corrupt_open_batch_is_preserved(tg):
    from bot.services import dialogue_pause

    returns.collect(tg.bot, msg(tg.uid, 10, "А").message.as_(tg.bot))
    file, = session_log._sessions_dir().glob("*.jsonl")
    file.write_text('{"text":')
    tg.bot.get_updates = AsyncMock(side_effect=[[msg(tg.uid, 11, "Б")], []])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    assert file.read_text() == '{"text":'
    assert (dialogue_pause.folder(tg.bot.id, tg.uid) / "input-11.json").exists()
    assert not tg.calls
