"""Ожидаемые инварианты при сбоях Ucho. Красный тест означает нарушение."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from aiogram.types import Update
from test_apples import CHOSEN, QUESTION, REACTION
from test_apples import tg as tg_fixture

from bot import apple_telegram, recovery, session, session_log, userctx
from bot import request_runtime as rr
from bot.errors import VaultError
from bot.intake import DurableDispatcher
from bot.services import dialogue_memory, private_delivery, returns

tg = tg_fixture

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def separate_vault(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    monkeypatch.setattr(userctx, "VAULT_PATH", root)
    monkeypatch.setattr(session, "VAULT_PATH", root)


def dm(uid, mid, text, parent=None):
    return Update.model_validate(
        {
            "update_id": mid,
            "message": {
                "message_id": mid,
                "text": text,
                "date": 1750000000,
                "chat": {"type": "private", "id": uid},
                "from": {"id": uid, "is_bot": False, "first_name": "A"},
                "reply_to_message": parent,
            },
        }
    )


async def drain():
    await asyncio.gather(*(req.task for req in list(rr._active.values())))


async def backlog(tg, updates):
    tg.bot.get_updates = AsyncMock(side_effect=[updates, []] if updates else [[]])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await drain()


async def test_blocked_one_recipient(tg):
    async def blocked(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.chat_id == tg.uid:
            raise TelegramForbiddenError(method=method, message="blocked")
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = blocked
    await backlog(tg, [dm(tg.uid, 50, "/pebble"), dm(tg.uid + 500, 51, "/admin")])
    assert [m.chat_id for m in tg.calls] == [tg.uid + 500]


async def test_first_notice_cannot_hold_second_period_open(tg):
    second = tg.uid + 1

    async def cancel(bot, method, **kwargs):
        raise asyncio.CancelledError

    tg.bot.session.side_effect = cancel
    with pytest.raises(asyncio.CancelledError):
        await backlog(tg, [dm(tg.uid, 41, "/pebble"), dm(second, 42, "Было")])
    with userctx.user_scope(second):
        record = rr.bot_state(rr.load_state(), tg.bot.id)
        assert not record.get("backlog") and len(record["returns"]) == 1
        returns.collect(tg.bot, dm(second, 43, "Стало").message.as_(tg.bot))
        record = rr.bot_state(rr.load_state(), tg.bot.id)
        assert record["backlog"]["sid"] != record["returns"][0]["sid"]


@pytest.mark.parametrize("restart", [True, False])
async def test_command_does_not_block_another_chat(tg, monkeypatch, restart):
    from bot.services import apples

    started, release = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        started.set()
        await release.wait()
        return {"text": "Снова здесь.", "mask": "plain"}

    pebble = AsyncMock()
    monkeypatch.setattr(apple_telegram, "cmd_pebble", pebble)
    monkeypatch.setattr(apples, "generate", generate)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(tg.uid, 100, "Привет")], []])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await asyncio.wait_for(started.wait(), 5)
    with rr.defer():
        await asyncio.wait_for(tg.feed({"text": "/pebble", "message_id": 102}), 2)
    await tg.feed("/pebble", uid=tg.uid + 1)
    assert [c.args[0].chat.id for c in pebble.await_args_list] == [tg.uid + 1]
    if restart:
        await rr.shutdown()
        release.set()
        await backlog(tg, [])
        assert any(m.text == "Я вернулась." for m in tg.calls)
        assert pebble.await_count == 1
    else:
        release.set()
        await asyncio.gather(*list(rr._background))
        await drain()
        assert pebble.await_count == 2
    assert not rr.bot_state(rr.load_state(), tg.bot.id).get("delayed_commands")


async def test_offline_ask_link(tg, stub_completion):
    stub_completion(AsyncMock(side_effect=[CHOSEN, QUESTION, CHOSEN, REACTION]))
    await tg.feed("/ask")
    await tg.feed(tg.button("write"), tap=1000 + len(tg.calls))
    ask = dialogue_memory.question_for(tg.bot.id)
    assert ask and ask["text"] == QUESTION["text"]
    await backlog(tg, [dm(tg.uid, 2000, "Финик"), dm(tg.uid, 2001, "Ему пять лет")])
    turns = [e for e in session_log.iter_events() if e["role"] == "user"]
    assert len(turns) == 2
    print("ASK", [e["metadata"].get("ask_event_id") for e in turns])
    assert [e["metadata"].get("ask_event_id") for e in turns] == [ask["event_id"], None]


def delivery_tap(tg, mid, action="resend"):
    letter = private_delivery.current(tg.bot.id)
    return Update.model_validate({
        "update_id": mid,
        "callback_query": {
            "id": str(mid), "chat_instance": "private", "data": tg.button(action),
            "from": {"id": tg.uid, "is_bot": False, "first_name": "Читатель"},
            "message": {
                "message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"},
                "from": {"id": tg.bot.id, "is_bot": True, "first_name": "Лиза"},
                "text": tg.calls[-1].text, "reply_markup": tg.calls[-1].reply_markup,
            },
        },
    })


async def uncertain(tg, stub_completion, *, legacy=False):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))

    async def timeout(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.text == REACTION["text"]:
            raise TimeoutError
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = timeout
    await tg.feed("Привет")
    await rr.shutdown()
    letter = private_delivery.current(tg.bot.id)
    assert letter["status"] == "unknown" and letter["prompt"]
    if legacy:
        # В журнале версий с ForceReply не было ключа клавиатуры.
        del letter["prompt_token"]
        assert private_delivery.save(letter)
    tg.bot.session.side_effect = tg.transport
    return {"message_id": letter["prompt"], "date": 10, "chat": {"id": tg.uid, "type": "private"}}


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("decision", ["нет", "дошло", "да"])
async def test_legacy_reply_to_prompt(tg, stub_completion, decision, offline):
    parent = await uncertain(tg, stub_completion, legacy=True)
    before = len(tg.calls)
    if offline:
        await backlog(tg, [dm(tg.uid, 2110, decision, parent)])
    else:
        await tg.feed({"text": decision, "reply_to_message": parent})
    status = private_delivery.current(tg.bot.id)["status"]
    if decision == "да":
        assert status == "sent" and len(tg.calls) == before + 1
        await backlog(tg, [dm(tg.uid, 2110, decision, parent)])
        assert len(tg.calls) == before + 1
        assert sum(e["role"] == "assistant" for e in session_log.iter_events()) == 1
    else:
        assert status == {"нет": "declined", "дошло": "confirmed_by_user"}[decision]


async def test_sent_reply_survives_raw_write_failure(tg, stub_completion, monkeypatch):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    original = session_log.append_required

    def fail(**kw):
        if kw["role"] == "assistant":
            raise VaultError("disk")
        return original(**kw)

    with monkeypatch.context() as patch:
        patch.setattr(session_log, "append_required", fail)
        await tg.feed("Привет")
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1
    await rr.shutdown()
    session.restore_all(only_uid=tg.uid, restore_voice=False)
    await backlog(tg, [])
    await apple_telegram.restore_reaction(tg.bot)
    events = session_log.iter_events()
    print("SENT", private_delivery.current(tg.bot.id)["status"], [e["role"] for e in events])
    assert [e["role"] for e in events] == ["user", "assistant"]
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1


async def test_old_batch_after_live_reply(tg, stub_completion, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    from bot.services import apples

    attempts = []

    async def generate(mode, **kw):
        attempts.append(kw["text"])
        if len(attempts) == 1:
            started.set()
            await release.wait()
        return {"text": "ответ " + kw["text"], "mask": "plain"}

    monkeypatch.setattr(apples, "generate", generate)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(tg.uid, 10, "из простоя")], []])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await asyncio.wait_for(started.wait(), 10)
    live = asyncio.create_task(tg.feed({"text": "после запуска", "message_id": 11}))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(live, 10)
    await drain()
    assert [m.text for m in tg.calls if m.text.startswith("ответ ")] == [
        "ответ из простоя",
        "ответ после запуска",
    ]
    await rr.shutdown()
    await backlog(tg, [])
    old = rr.bot_state(rr.load_state(), tg.bot.id).get("backlog")
    print("ORDER", attempts, [m.text for m in tg.calls], "old_batch", bool(old))
    await backlog(tg, [dm(tg.uid, 12, "следующий простой")])
    print("NEXT", attempts)
    assert not old and "из простоя" not in attempts[-1]


async def test_new_batch_after_crash_before_close(tg, monkeypatch):
    from bot.services import apples

    generate = AsyncMock(return_value={"text": "Ответ на первое", "mask": "plain"})
    monkeypatch.setattr(apples, "generate", generate)
    saved = {}

    def snapshot(bot_id, sid):
        # Снимок в момент, когда Telegram и журнал уже подтвердили ответ.
        saved["state"] = rr.load_state()

    with monkeypatch.context() as m:
        m.setattr(returns, "close", snapshot)
        await backlog(tg, [dm(tg.uid, 101, "первое")])
    assert generate.await_count == 1
    assert rr.bot_state(saved["state"], tg.bot.id)["latest"]["delivery"]["status"] == "sent"
    await rr.shutdown()
    rr.save_state(saved["state"])
    await backlog(tg, [dm(tg.uid, 102, "второе")])
    await backlog(tg, [])
    rec = rr.bot_state(rr.load_state(), tg.bot.id)
    print(
        "AFTER CRASH",
        [(r["role"], r["text"]) for r in session_log.iter_events()],
        rec["seen"],
        "open",
        bool(rec.get("backlog")),
        "generation count",
        generate.await_count,
    )
    assert generate.await_count == 2 and generate.await_args.kwargs["text"] == "второе"


@pytest.mark.parametrize("after_append", [False, True])
async def test_reconcile_before_replacement(tg, stub_completion, monkeypatch, after_append):
    stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
    original = session_log.append_required

    def fail(**kwargs):
        if kwargs["role"] == "assistant":
            if after_append:
                original(**kwargs)
            raise VaultError("disk")
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(session_log, "append_required", fail)
        await tg.feed("Вход")
    await tg.feed("/pebble")
    await backlog(tg, [])
    await backlog(tg, [])
    assert [e["role"] for e in session_log.iter_events()] == ["user", "assistant"]
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1
