"""Регрессии при сбоях диска, восстановлении и повторной доставке."""
import os
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from test_apples import CHOSEN, REACTION
from test_apples import tg as apples_fixture

from bot import (
    apple_telegram as app,
)
from bot import (
    backup,
    session,
    session_log,
)
from bot import (
    request_runtime as rr,
)
from bot.errors import VaultError

tg = apples_fixture


@pytest.mark.parametrize("keep", [1, 4])
@pytest.mark.parametrize("nested", [True, False])
def test_unreadable_child(tmp_path, monkeypatch, keep, nested):
    source, dest = tmp_path / "src", tmp_path / "snapshots"
    child = source / "users"
    child.mkdir(parents=True)
    (child / "data").write_text("keep")
    old = [backup.create_backup(source, dest, keep=keep) for _ in range(keep)]
    if not nested:
        child = source
    real = os.scandir

    def broken(p):
        if p == child or str(p) == str(child):
            raise PermissionError("fixture")
        return real(p)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", broken)
        with pytest.raises(PermissionError):
            backup.create_backup(source, dest, keep=keep)
    assert all(backup.verify_backup(s.path) for s in old)
    restored = backup.restore_backup(old[-1].path, tmp_path / "restore")
    assert (restored / "users" / "data").read_text() == "keep"


def test_sync_error(tmp_path, monkeypatch):
    from bot.atomic import atomic_write_bytes, atomic_write_text

    path = tmp_path / "state"
    path.write_text("old")
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("disk")))
    for save, data in [(atomic_write_text, "new"), (atomic_write_bytes, b"new")]:
        with pytest.raises(OSError):
            save(path, data)
        assert path.read_text() == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
async def test_early_seen(tg, stub_completion, monkeypatch, after):
    append = session_log.append_required

    def fail(**kwargs):
        if after:
            append(**kwargs)
        raise VaultError("disk failure")

    model = AsyncMock(side_effect=[CHOSEN, REACTION])
    stub_completion(model)
    with monkeypatch.context() as m:
        m.setattr(
            session_log, "append_required", fail
        )
        try:
            await tg.feed("letter")
        except VaultError:
            pass
    await rr.shutdown()
    state = rr.bot_state(rr.load_state(), tg.bot.id)
    await tg.feed({"text": "letter", "message_id": 1})
    print(
        "RAW REPLAY", state["latest"], len(session_log.iter_events()), model.await_count
    )
    assert "message:1" not in state["seen"]
    assert len([e for e in session_log.iter_events() if e["role"] == "user"]) == 1
    assert model.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,status,count", [("resend", "sent", 2), ("received", "confirmed_by_user", 1),
                                                 ("decline", "declined", 1)])
async def test_uncertain_dm(tg, stub_completion, monkeypatch, choice, status, count):
    model = AsyncMock(side_effect=[CHOSEN, REACTION, REACTION])
    stub_completion(model)
    first = True

    async def accept_then_timeout(bot, method, **kwargs):
        nonlocal first
        result = await tg.transport(bot, method, **kwargs)
        if (
            first
            and isinstance(method, SendMessage)
            and method.text == REACTION["text"]
        ):
            first = False
            raise TimeoutError("after receipt")
        return result

    tg.bot.session.side_effect = accept_then_timeout
    await tg.feed("letter")
    await rr.shutdown()
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    record = rr.bot_state(rr.load_state(), tg.bot.id)
    pending = session.get().pending_answer_event_id
    assert not rr.can_recover(tg.bot.id, pending)
    await app.restore_reaction(tg.bot)
    receipt = record["latest"]["delivery"]
    assert receipt["status"] == "unknown"
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1
    prompt = tg.calls[-1]
    assert prompt.text == "Не уверена, дошло ли моё письмо. Прислать его ещё раз?"
    assert [[b.text for b in row] for row in prompt.reply_markup.inline_keyboard] == [
        ["Прислать ещё раз"], ["Уже дошло", "Не надо"],
    ]
    resend = tg.button("resend")
    await tg.feed(tg.button(choice), tap=receipt["prompt"])
    await tg.feed(resend, tap=receipt["prompt"])
    edits = [c.args[1] for c in tg.bot.session.await_args_list if isinstance(c.args[1], EditMessageReplyMarkup)]
    assert len(edits) == 1 and edits[0].reply_markup is None
    assert edits[0].message_id == receipt["prompt"] and edits[0].chat_id == tg.uid
    assert sum(m.text == REACTION["text"] for m in tg.calls) == count
    assert rr.bot_state(rr.load_state(), tg.bot.id)["latest"]["delivery"]["status"] == status
    assert model.await_count == 2


@pytest.mark.parametrize("legacy_first", [False, True])
def test_restore_permissions(tmp_path, monkeypatch, legacy_first):
    from bot import userctx
    from bot.owner.access import Directory, Grant
    from bot.owner.ledger import Ledger

    source, dest = tmp_path / "vault", tmp_path / "snapshots"
    monkeypatch.setattr(userctx, "VAULT_PATH", source)
    book = Ledger(42)
    people = Directory(book)
    grant = Grant(124, "synthetic", role="publisher", rooms={"-12": "*"})
    assert people.change(grant) and people.get(124).allows("publish", -12)
    invite = people.invite(Grant(0, "test"))
    snap = backup.create_backup(source, dest)
    assert people.change(grant, existing=True, remove=True) and not people.get(124)
    restored = backup.restore_backup(snap.path, tmp_path / "restore")
    monkeypatch.setattr(userctx, "VAULT_PATH", restored)
    if legacy_first:
        import sqlite3

        from bot.owner.ledger import put
        with sqlite3.connect(restored / ".ucho/admin-42.sqlite3") as db:
            put(db, "restored", (restored / ".ucho/restored").read_text("ascii"))
        db.close()
    recovered = Ledger(42)
    assert recovered.restoring and not Directory(recovered).get(124)
    people = Directory(Ledger(42))
    assert not people.get(124) and invite not in people.pending()
    (key, candidate), = people.pending().items()
    assert candidate.identity != grant.identity
    assert people.change(candidate, invite=key)
    assert Directory(Ledger(42)).get(124).allows("publish", -12)


@pytest.mark.asyncio
async def test_memory_budget(as_user, monkeypatch):
    from bot import llm
    from bot.services import apples
    from bot.services import dialogue_memory as dm

    turns = [
        [dict(metadata={}, role="user", ts="1", text="ok", event_id=str(n))]
        for n in range(241)
    ]
    mock = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(llm, "generate_json", mock)
    assert await dm.refresh(1, apples.active_edition(), turns=turns)
    print("MEMORY COLD BATCHES 241", mock.await_count)
    assert mock.await_count == 61


def test_reads(as_user, monkeypatch):
    import json
    from pathlib import Path
    from time import monotonic

    from bot.services import dialogue_memory as dm

    folder = session_log._sessions_dir()
    folder.mkdir(parents=True, exist_ok=True)
    real = Path.read_text
    reads = []

    def track(p, *args, **kwargs):
        if p.suffix == ".jsonl":
            reads.append(p)
        return real(p, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track)
    for n in range(1000):
        row = dict(
            metadata={"dialogue": True},
            telegram_bot_id=1,
            telegram_message_id=n,
            role="user",
            ts="1",
            text="ok",
            event_id=str(n),
            session_id=str(n),
            kind="note",
        )
        (folder / f"{n:032x}.jsonl").write_text(json.dumps(row) + "\n")
        if n in (99, 999):
            reads.clear()
            start = monotonic()
            turns = dm._turns(1)
            elapsed = monotonic() - start
            assert len(reads) == len(turns) == n + 1
            from bot import userctx

            root = userctx.user_root()
            start = monotonic()
            snap = backup.create_backup(root, root.parent / "snapshots")
            duration = monotonic() - start
            assert backup.verify_backup(snap.path)
            print("HISTORY", n + 1, "READ", round(elapsed, 3), "BACKUP", round(duration, 3))


@pytest.mark.asyncio
async def test_partial_uses_confirmed_prefix_once(tg, stub_completion, monkeypatch):
    from bot.services import session_messages

    model = AsyncMock(side_effect=[CHOSEN, REACTION])
    stub_completion(model)
    monkeypatch.setattr(session_messages, "TG_MSG_LIMIT", 12)
    parts = session_messages.split_for_telegram(REACTION["text"], limit=12, as_html=True)
    assert len(parts) > 1
    failed = False

    async def timeout(bot, method, **kwargs):
        nonlocal failed
        if isinstance(method, SendMessage) and method.text == parts[1] and not failed:
            failed = True
            raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = timeout
    await tg.feed("letter")
    receipt = rr.bot_state(rr.load_state(), tg.bot.id)["latest"]["delivery"]
    assert receipt["index"] == 1 and receipt["status"] == "unknown"
    prompt = tg.calls[-1]
    assert prompt.text == "Не уверена, дошло ли продолжение. Дослать его?"
    assert [[b.text for b in row] for row in prompt.reply_markup.inline_keyboard] == [
        ["Дослать"], ["Уже дошло", "Не надо"],
    ]
    await tg.feed(tg.button("resend"), tap=receipt["prompt"])
    assert [m.text for m in tg.calls if m.text in parts] == parts
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_failed_prompt_not_retried(tg, stub_completion):
    from bot.services import private_delivery

    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    attempts = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendMessage) and (method.text == REACTION["text"] or private_delivery.ASK in method.text):
            attempts.append(method.text)
            raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = transport
    await tg.feed("letter")
    await private_delivery.clarify(tg.bot)
    await private_delivery.clarify(tg.bot)
    assert len(attempts) == 2
    assert private_delivery.current(tg.bot.id)["status"] == "unknown"
