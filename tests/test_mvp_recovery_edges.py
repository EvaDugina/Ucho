"""Сверка приёма, доставки и полномочий на стыках между записями."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import TextQuote
from mvp_harness import call_info, dispatcher, press
from test_admin_expansion import rig as rig_fixture
from test_delegates import EDITOR, draft, grant, last, tap, update
from test_groups import CHAT, OWNER
from test_mvp_telegram import attach
from test_mvp_telegram import dm as admin_dm
from test_owner import choose_model, click, mount, private
from test_preflight_boundaries import backlog, dm, drain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture

from bot import llm, recovery, session, session_log
from bot import request_runtime as rr
from bot.owner.ledger import office
from bot.repositories import request_state as journal
from bot.services import apples, private_delivery, returns
from bot.services import dialogue_pause as pause

rig = rig_fixture
tg = tg_fixture
pytestmark = pytest.mark.asyncio


def model(monkeypatch):
    result = AsyncMock(return_value={"mask": "plain", "text": "Пробный ответ"})
    monkeypatch.setattr(apples, "generate", result)
    return result


def owner_restart(r):
    del r.bot._apple_admin
    mount(r)
    r.service = office(r.bot)
    r.book = r.service.book


@pytest.mark.parametrize("cycle", ["control", "atomic", "crash", "hard_exit"])
async def test_regrant_after_cut(rig, cycle, monkeypatch):
    r = rig
    await r.active()
    await r.join(chat=-701)
    await r.press(r.sent[-1][0])
    g = grant(r, rooms={"-701": "editor"})
    await draft(r, "Рассылка на согласование")
    await tap(r, "📩")
    item = next(iter(r.service.publisher.book.items.values()))
    assert item.stage == "review"
    if cycle != "control":
        g.rooms["-701"] = "observer"
        if cycle == "atomic":
            update(r, g)
        elif cycle == "hard_exit":
            # Отдельный интерпретатор исключает наследование потоков тестового процесса.
            import subprocess
            import sys

            worker = """
import json, os, sys
from bot.owner.access import Grant, Directory
from bot.owner.ledger import Ledger
d=Directory(Ledger(int(sys.argv[1])))
ok=d.change(Grant(**json.loads(sys.stdin.read())),existing=True)
os._exit(0 if ok else 1)
"""
            subprocess.run(
                [sys.executable, "-c", worker, str(r.bot.id)],
                input=g.dump(),
                text=True,
                env=dict(os.environ, VAULT_PATH=str(r.book.root), OWNER_TELEGRAM_ID=str(OWNER)),
                check=True,
                timeout=30,
            )
        else:
            # Остановка после commit таблицы delegates, перед service.changed().
            from bot.owner.team import Team

            team = Team(SimpleNamespace(ui=r.service.ui, service=r.service))

            def interrupt(uid):
                raise OSError("after SQLite commit, before invalidation")

            with monkeypatch.context() as patch:
                patch.setattr(r.service, "changed", interrupt)
                with pytest.raises(OSError):
                    await team.commit(g, existing=True)
        assert not r.service.directory.get(EDITOR).allows("submit", -701)
    owner_restart(r)
    g = r.service.directory.get(EDITOR)
    assert g.allows("submit", -701) == (cycle == "control")
    g.rooms["-701"] = "editor"
    update(r, g)
    item = next(iter(r.service.publisher.book.items.values()))
    await private(r, "/admin")
    await click(r, "Требуют")
    await click(r, "📩 На согласовании")
    await click(r, "✅", last(r, OWNER))
    posted = [m.chat.id for m, _ in r.sent if m.chat.id < 0 and m.text == "Ответ Лизы"]

    assert posted.count(CHAT) == 1 and posted.count(-701) == int(cycle == "control")


@pytest.mark.parametrize("case", ["member", "left", "timeout"])
async def test_membership_during_edit(rig, case, monkeypatch):
    r = rig
    await r.active()
    await r.agree()
    await r.text("Открытая цитата", message_thread_id=44, is_topic_message=True)
    await r.text("Не выбранный контекст")
    grant(r)
    choose_model(monkeypatch, iter([1]))
    await draft(r, reply=True)
    await tap(r, "📩")
    prompt = await click(r, "💬 Дать", last(r, OWNER))
    llm._completion.reset_mock()

    def member(chat, uid):
        if uid == OWNER and llm._completion.await_count:
            if case == "timeout":
                raise TimeoutError
            if case == "left":
                return SimpleNamespace(status="left")
        return r.member(chat, uid)

    r.bot.get_chat_member.side_effect = member
    await private(r, "Сделай короче", prompt)
    data = [json.loads(c.args[1][1]["content"]) for c in llm._completion.await_args_list]

    assert "history" in data[0]
    if case == "member":
        assert len(data) == 2
    else:
        assert all("Не выбранный контекст" not in str(t) for t in data[1:])


@pytest.mark.parametrize("sequence", ["before", "after", "two"])
async def test_migration_stability(rig, sequence):
    r = rig
    await r.active()
    grant(r, role="admin", future=True, rooms={str(CHAT): ""})
    if sequence == "before":
        await r.text(None, migrate_to_chat_id=-887)
    await r.join(chat=-887)
    if sequence == "before":
        assert not r.service.directory.get(EDITOR).allows("publish", -887)
    if sequence == "two":
        owner_restart(r)
    await r.text(None, chat=-887, migrate_from_chat_id=CHAT)
    await r.text(None, migrate_to_chat_id=-887)
    owner_restart(r)
    g = r.service.directory.get(EDITOR)

    assert not g.allows("publish", -887) and not g.allows("publish", CHAT)


@pytest.mark.parametrize(
    "field", ["valid", "reply_no_text", "reply_bad_type", "malformed_ask", "duplicate_sid"]
)
async def test_queue_input_not_lost(tg, monkeypatch, field):
    gen = model(monkeypatch)
    m = dm(tg.uid, 6100, "Первая")
    returns.collect(tg.bot, m.message.as_(tg.bot))
    returns.seal_pending(tg.bot.id)
    if field == "duplicate_sid":
        returns.collect(tg.bot, dm(tg.uid, 6101, "Вторая").message.as_(tg.bot))
        returns.seal_pending(tg.bot.id)
        st = journal.load_state()
        q = journal.bot_state(st, tg.bot.id)["returns"]
        q[1]["sid"] = q[0]["sid"]
        journal.save_state(st)
    else:
        (p,) = session_log._sessions_dir().glob("*.jsonl")
        row = json.loads(p.read_text())
        if field == "reply_no_text":
            row["metadata"]["reply"] = {"role": "assistant"}
        if field == "reply_bad_type":
            row["metadata"]["reply"] = ["text"]
        if field == "malformed_ask":
            row["metadata"]["ask_event_id"] = ["wrong"]
        p.write_text(json.dumps(row) + "\n")
    for attempt in range(2):
        updates = [dm(tg.uid + 1, 6102, "/admin")] if not attempt else []
        if field == "malformed_ask" and attempt:
            updates = [dm(tg.uid, 6103, "Дальше")]
        await backlog(tg, updates)
        await rr.shutdown()
    held = pause.paused(tg.bot.id, tg.uid)
    state = journal.bot_state(journal.load_state(), tg.bot.id)
    assert call_info(tg).count("Я вернулась.") == 1

    if field == "valid":
        assert not held and gen.await_count == 1 and not state.get("returns")
    else:
        assert held and gen.await_count == 0


@pytest.mark.parametrize("caption", [False, True])
@pytest.mark.parametrize("kind", ["command", "ordinary"])
@pytest.mark.parametrize("held", [False, True])
async def test_held_command_quote(tg, monkeypatch, caption, held, kind):
    from aiogram.types import PhotoSize

    gen = model(monkeypatch)
    full = "/war Скрыто" if kind == "command" else "Тема Скрыто"
    original = dm(tg.uid, 60, full).message
    if caption:
        original = original.model_copy(
            update={
                "text": None,
                "caption": full,
                "photo": [PhotoSize(file_id="local", file_unique_id="id1", width=20, height=20)],
            }
        )
    child = dm(tg.uid, 61, "Другая реплика", original)
    if kind == "command":
        child = child.model_copy(
            update={
                "message": child.message.model_copy(
                    update={"quote": TextQuote(text="Скрыто", position=5, is_manual=True)}
                )
            }
        )
    if held:
        pause.hold(tg.bot, tg.uid, child.message)
        assert await pause.reopen(tg.bot, tg.uid)
        await drain()
    else:
        await backlog(tg, [child])
    raw = "Скрыто" in str(session_log.iter_events())
    sent = "Скрыто" in str(gen.await_args_list)

    assert gen.await_count == 1 and raw == (kind == "ordinary") and sent == (kind == "ordinary")


@pytest.mark.parametrize("choice", ["normal", "space", "forward_empty"])
async def test_war_input_unusable(rig, monkeypatch, choice):
    from aiogram.types import MessageOriginHiddenUser, PhotoSize

    from bot.owner.war import pending_input

    r = rig
    await rr.shutdown()
    attach(r, monkeypatch)
    await private(r, "/news")
    await click(r, "Прислать свою")
    mount(r)
    attach(r, monkeypatch)
    gen = model(monkeypatch)
    msg = admin_dm(1831, "   " if choice == "space" else "Новость")
    if choice == "forward_empty":
        msg = msg.model_copy(
            update={
                "message": msg.message.model_copy(
                    update={
                        "text": None,
                        "photo": [
                            PhotoSize(file_id="local", file_unique_id="id1", width=20, height=20)
                        ],
                        "forward_origin": MessageOriginHiddenUser(
                            sender_user_name="Тест", date=1750000000
                        ),
                    }
                )
            }
        )
    r.bot.get_updates = AsyncMock(side_effect=[[msg], []])
    assert await recovery.process_offline_backlog(r.bot, r.dp)
    prompts = [m for m, _ in r.sent if "Куда отнести" in m.text]
    if prompts:
        await press(r, dispatcher(r), prompts[-1], "Для разговора", 1832)
        await drain()
    await rr.shutdown()
    owner_restart(r)
    attach(r, monkeypatch)
    r.bot.get_updates = AsyncMock(return_value=[])
    assert await recovery.process_offline_backlog(r.bot, r.dp)
    await drain()
    await private(r, "/news")
    state = pending_input(r.bot.id, OWNER)

    assert not state or state["step"] != "dialogue"
    assert gen.await_count == int(choice == "normal")


@pytest.mark.parametrize("field", ["valid", "ts", "bad_question", "bad_reply", "broken_utf8"])
async def test_unrelated_history(tg, monkeypatch, field):
    gen = model(monkeypatch)
    session_log.append_required(
        session_id="preexisting",
        role="user",
        kind="note",
        message_id=79,
        text="Прежний ход",
        metadata={"dialogue": True},
    )
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    row = json.loads(path.read_text())
    if field == "ts":
        row.pop("ts")
    if field == "bad_question":
        row["metadata"].update(ask_event_id="preexisting:000001", reply=None)
    if field == "bad_reply":
        row["metadata"].update(ask_event_id="preexisting:000002", reply="text")
    path.write_bytes(
        b'{"bad":"\xd0' if field == "broken_utf8" else (json.dumps(row) + "\n").encode()
    )
    for _ in range(2):
        await backlog(tg, [dm(tg.uid, 707, "Свежая реплика"), dm(tg.uid + 1, 708, "/war")])
        await rr.shutdown()
    calls = call_info(tg)

    assert calls.count("Я вернулась.") == 1
    assert calls.count("Пробный ответ") == 1 and gen.await_count == 1


@pytest.mark.parametrize("mode", ["valid", "no_lf", "partial"])
async def test_jsonl_append(tg, monkeypatch, mode):
    gen = model(monkeypatch)
    first = dm(tg.uid, 80, "Первая")
    returns.collect(tg.bot, first.message.as_(tg.bot))
    (p,) = session_log._sessions_dir().glob("*.jsonl")
    if mode == "no_lf":
        p.write_bytes(p.read_bytes().rstrip(b"\n"))
    if mode == "partial":
        p.write_bytes(p.read_bytes() + b"{")
    before = p.read_bytes()
    nxt = dm(tg.uid, 81, "Вторая")
    await backlog(tg, [nxt, dm(tg.uid + 1, 87, "/war")])
    held = (pause.folder(tg.bot.id, tg.uid) / "input-81.json").is_file()
    texts = [e["text"] for e in session_log.iter_events() if e["role"] == "user"]

    assert call_info(tg).count("Я вернулась.") == 1
    assert (held and before == p.read_bytes()) or (
        texts == ["Первая", "Вторая"] and gen.await_count == 1
    )


async def test_recorded_spans_must_match(tg, monkeypatch, old_dialogue_marks):
    gen = model(monkeypatch)
    gen.return_value["spans"] = [{"type": "spoiler", "text": "ответ"}]
    await tg.feed({"message_id": 113, "text": "Вопрос"})
    old_dialogue_marks.undo()
    await rr.shutdown()
    (path,) = session_log._sessions_dir().glob("*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["metadata"]["entities"][0]["offset"] -= 1
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    letter = private_delivery.current(tg.bot.id)
    assert letter["recorded"]
    with pytest.raises(ValueError, match="conflicting delivery"):
        private_delivery.confirmed_prefix(letter)
    gen.assert_awaited_once()


@pytest.mark.parametrize("mode", ["valid", "erased", "false", "review"])
async def test_recorded_before_replacement(tg, monkeypatch, mode):
    gen = model(monkeypatch)
    await tg.feed({"message_id": 111, "text": "Первая"})
    await rr.shutdown()
    st = journal.load_state()
    receipt = journal.bot_state(st, tg.bot.id)["latest"]["delivery"]
    mid = receipt["ids"][0]
    assert receipt["recorded"]
    (p,) = session_log._sessions_dir().glob("*.jsonl")
    if mode != "valid":
        p.write_bytes(p.read_bytes().split(b"\n")[0] + b"\n")
    if mode == "false":
        receipt["recorded"] = False
        journal.save_state(st)
    if mode == "review":
        pause.hold(tg.bot, tg.uid)
        assert await pause.reopen(tg.bot, tg.uid)
    await backlog(tg, [dm(tg.uid, 112, "Следующая")])
    known = [
        e
        for e in session_log.iter_events()
        if e["role"] == "assistant" and e["telegram_message_id"] == mid
    ]
    held = pause.paused(tg.bot.id, tg.uid)

    assert (held and gen.await_count == 1) or (len(known) == 1 and gen.await_count == 2)


@pytest.mark.parametrize("outcome", ["success", "limit", "uncertain"])
async def test_receipt_question_failure(tg, monkeypatch, outcome):
    from aiogram.exceptions import TelegramRetryAfter

    gen = model(monkeypatch)
    checks = []

    async def send(bot, method, **kw):
        if isinstance(method, SendMessage):
            if method.text == "Пробный ответ":
                raise TimeoutError
            if private_delivery.CHOICES in method.text:
                checks.append(method.text)
                if len(checks) == 1:
                    if outcome == "limit":
                        raise TelegramRetryAfter(method=method, message="retry", retry_after=1)
                    if outcome == "uncertain":
                        raise TimeoutError
        return await tg.transport(bot, method, **kw)

    tg.bot.session.side_effect = send
    await tg.feed("Первая")
    await rr.shutdown()
    await asyncio.sleep(1.1)
    await backlog(tg, [])
    await backlog(tg, [])
    receipt = private_delivery.current(tg.bot.id)

    assert receipt["status"] == "unknown" and gen.await_count == 1
    if outcome == "uncertain":
        assert len(checks) == 1
    else:
        assert receipt.get("prompt") and len(checks) == (1 if outcome == "success" else 2)


@pytest.mark.parametrize("when", ["normal", "replayed", "silent", "later", "later_nohistory"])
async def test_live_after_raw_cut(tg, monkeypatch, when):
    from bot.errors import VaultError
    from bot.services import private_reply

    if when == "later_nohistory":
        s = journal.load_state()
        journal.bot_state(s, tg.bot.id)["sources"] = {"reaction": []}
        journal.save_state(s)
    event = dm(tg.uid, 4200, "Первая")
    gen = model(monkeypatch)
    old = session_log.append_required

    def append(**kw):
        old(**kw)
        raise VaultError("after append")

    if when == "normal":
        await dispatcher(tg)._process_update(tg.bot, event)
        await drain()
    else:
        with monkeypatch.context() as mock:
            mock.setattr(session_log, "append_required", append)
            with pytest.raises(VaultError):
                await dispatcher(tg)._process_update(tg.bot, event)
    await rr.shutdown()
    session.activate(None)
    pause.restore_owner(tg.bot, tg.uid)
    updates = {
        "normal": [],
        "replayed": [event],
        "silent": [],
        "later": [dm(tg.uid, 4201, "Вторая")],
        "later_nohistory": [dm(tg.uid, 4201, "Вторая")],
    }[when]
    await backlog(tg, updates)
    await private_reply.resume_owner(tg.bot)
    await drain()
    assert journal.bot_state(journal.load_state(), tg.bot.id)["latest"]["status"] == "completed"
    texts = [c.kwargs["text"] for c in gen.await_args_list]
    history = gen.await_args.kwargs.get("context", {}).get("history", []) if gen.await_count else []

    if when.startswith("later"):
        assert (
            len(texts) == 1
            and "Вторая" in texts[0]
            and ("Первая" in texts[0] or "Первая" in str(history))
        )
    else:
        assert texts == ["Первая"]


@pytest.mark.parametrize("bad", ["valid", "waiting", "war", "sources", "seen", "unknown_status"])
async def test_semantic_request(tg, monkeypatch, bad):
    gen = model(monkeypatch)
    state = journal.load_state()
    rec = journal.bot_state(state, tg.bot.id)
    if bad == "waiting":
        rec["waiting"] = {"bogus": True}
    if bad == "war":
        from bot.owner.war import input_path

        p = input_path(tg.bot.id, tg.uid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"broken":true}')
    if bad == "sources":
        rec["sources"] = {"reaction": None}
    if bad == "seen":
        rec["seen"] = [["not a string"]]
    if bad == "unknown_status":
        rec["latest"] = {"status": ["running"], "id": "message:12", "raw_event_id": "broken"}
    journal.save_state(state)
    await backlog(tg, [dm(tg.uid, 512, "Сохранить"), dm(tg.uid + 1, 513, "/war")])
    await rr.shutdown()
    await backlog(tg, [])
    held = pause.paused(tg.bot.id, tg.uid)

    assert call_info(tg).count("Я вернулась.") == 1
    assert (held and not gen.await_count) or (
        not held and gen.await_count == 1 and call_info(tg).count("Пробный ответ") == 1
    )


@pytest.mark.parametrize("what", ["none", "revoke", "rejoin"])
async def test_edit_loses_old_consent(rig, monkeypatch, what):
    r = rig
    await r.active()
    panel = await r.agree()
    await r.agree(3)
    await r.text("Не выбран")
    await r.text("Выбран", uid=3)
    grant(r)
    choose_model(monkeypatch, iter([2]))
    await draft(r, reply=True)
    await tap(r, "📩")
    card = last(r, OWNER)
    prompt = await click(r, "💬 Дать", card)
    first = asyncio.Event()
    release = asyncio.Event()
    saved = llm._completion

    async def wait(*args, **kwargs):
        first.set()
        await release.wait()
        return await saved(*args, **kwargs)

    monkeypatch.setattr(llm, "_completion", wait)
    work = asyncio.create_task(private(r, "Сделай мягче", prompt))
    await asyncio.wait_for(first.wait(), 4)
    if what != "none":
        await r.press(panel, uid=2)
    if what == "rejoin":
        await r.press(last(r, 2), uid=2)
        await r.press(last(r, 2), uid=2)
        assert "2" in r.room.grants
    release.set()
    await asyncio.wait_for(work, 4)
    await click(r, "✅", card)
    owner_restart(r)
    left = len(r.service.publisher.book.items)
    posts = [e for e in r.rows() if e["kind"] == "publication"]

    if what != "none":
        assert not left and not posts
    else:
        assert left + len(posts) == 1


@pytest.mark.parametrize("case", ["same_topic", "different", "wrong_time", "unique"])
async def test_bind_uncertain_reply(rig, case):
    r = rig
    await r.active()
    store = r.store
    for sequence in range(2 if case != "unique" else 1):
        topic = 45 if sequence and case == "different" else 44
        at = r.now - 10 if case == "wrong_time" else r.now
        store.append(
            r.room,
            uid=0,
            at=at,
            text="Реплика",
            ids=[],
            thread=topic,
            missing=[[0, at, at + 1]],
            kind="publication",
        )
    store.save(r.room)
    row = r.send(CHAT, "Реплика")
    r.start()
    r.store.bind_reply(r.room, row, 44)
    r.store.bind_reply(r.room, row, 44)
    rows = [e for e in r.rows() if row.message_id in e["ids"]]

    assert len(rows) == int(case in {"unique", "different"})
    assert all(x["thread"] == 44 for x in rows)


@pytest.mark.parametrize("revoke", ["none", "permission", "assignment"])
async def test_retry_after_change(rig, revoke):
    from aiogram.exceptions import TelegramBadRequest

    r = rig
    await r.active()
    await r.join(chat=-701)
    await r.press(r.sent[-1][0])
    g = grant(r, rooms={"-701": "editor"})
    await draft(r, "Рассылка на согласование")
    await tap(r, "📩")

    def refuse(chat, text, **kwargs):
        if chat == -701 and text == "Ответ Лизы":
            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text=text), message="denied")
        return r.send(chat, text, **kwargs)

    r.bot.send_message.side_effect = refuse
    await click(r, "✅", last(r, OWNER))
    r.bot.send_message.side_effect = r.send
    card = last(r, OWNER)
    assert "Повторить неудачные" in [
        b.text for row in card.reply_markup.inline_keyboard for b in row
    ]
    if revoke == "permission":
        g.rooms["-701"] = "observer"
        update(r, g)
        g.rooms["-701"] = "editor"
        update(r, g)
    elif revoke == "assignment":
        update(r, g, remove=True)
        grant(r, rooms={"-701": "editor"})
    await click(r, "Повторить неудачные", card)
    posts = [m.chat.id for m, _ in r.sent if m.chat.id < 0 and m.text == "Ответ Лизы"]

    assert posts.count(CHAT) == 1 and posts.count(-701) == int(revoke == "none")
