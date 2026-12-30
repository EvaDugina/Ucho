"""Ручной повтор использует оригинал Telegram и штатное ожидание согласия."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from aiogram.types import Message
from test_group_notices import button, card_tap, terms
from test_group_notices import rig as notice_rig
from test_groups import CHAT, FIRST, OWNER, channel, user

from bot import llm
from bot.groups import consent, reoffer
from bot.telegram_extras import CheckOriginal, DeleteNotice, SendPrivateNotice

rig = notice_rig
pytestmark = pytest.mark.asyncio


async def setup(r, *, sender=None, source_changes=None, legacy=False, **changes):
    hello = await r.active()
    msg = await r.text("Неужели?", parent=hello)
    if legacy:
        consent.pending(r.room, 2).pop("card")
    else:
        consent.forget(r.runtime, CHAT)
    r.store.save(r.room)
    r.now += 86400
    r.calls.clear()
    original = r.bot.session.side_effect
    source = msg.model_copy(update={"reply_to_message": None, "message_thread_id": hello.message_id})
    if sender:
        source = source.model_copy(update={"from_user": source.from_user.model_copy(update=sender)})
    if source_changes:
        source = source.model_copy(update=source_changes)
    probe = Message.model_validate(dict(message_id=0, ephemeral_message_id=789, date=r.now,
                                        chat=channel(CHAT), receiver_user=user(OWNER),
                                        reply_to_message=source)).model_copy(update=changes)

    async def telegram(bot, method, **kwargs):
        if isinstance(method, CheckOriginal) and method.ephemeral_message_parameters["receiver_user_id"] == OWNER:
            r.calls.append(method)
            return probe
        return await original(bot, method, **kwargs)

    r.bot.session.side_effect = telegram
    return dict(chat=CHAT, mid=msg.message_id, minute=int(msg.date.timestamp()) // 60,
                text=msg.text, author_id=2, parent_text=FIRST)


async def test_verified_legacy_replacement_once(rig):
    r = rig
    data = await setup(r, legacy=True)
    r.start()
    key = consent.pending(r.room, 2)["nonce"]
    assert await reoffer.repeat(r.runtime, **data) == "inactive"
    assert await reoffer.repeat(r.runtime, **data, replace_legacy=True) == "offered"
    assert await reoffer.repeat(r.runtime, **data, replace_legacy=True) == "inactive"
    assert sum(isinstance(c, SendPrivateNotice) for c in r.calls) == 1
    assert consent.pending(r.room, 2)["nonce"] == key and not r.room.grants
    await r.feed(card_tap(r))
    assert r.rows()[-1]["parent"] == data["mid"] and len(r.rows()) == 3


@pytest.mark.parametrize("case", ["granted", "newer", "absent"])
async def test_no_legacy_replacement_after_change(rig, case):
    r = rig
    data = await setup(r, legacy=case != "absent")
    if case == "granted":
        r.store.grant(r.room, 2)
    if case == "newer":
        await r.text("Ещё", parent=r.sent[-1][0])
    assert await reoffer.repeat(r.runtime, **data, replace_legacy=True) == "inactive"
    assert not any(isinstance(c, SendPrivateNotice) for c in r.calls)


async def test_local_reoffer_after_expiry_once(rig):
    r = rig
    data = await setup(r, sender={"first_name": "Другое имя профиля"})
    async with reoffer.local_requests(r.runtime) as path:
        for status in ("offered", "duplicate"):
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(json.dumps(data).encode() + b"\n")
            assert (await reader.readline()).strip().decode() == status
            writer.close()
            await writer.wait_closed()
    assert not path.exists()
    probe, cleanup, card = r.calls
    assert isinstance(probe, CheckOriginal) and probe.ephemeral_message_parameters == {"receiver_user_id": OWNER}
    assert isinstance(cleanup, DeleteNotice) and cleanup.receiver_user_id == OWNER
    assert isinstance(card, SendPrivateNotice) and card.ephemeral_message_parameters == {"receiver_user_id": 2}
    assert card.reply_parameters.message_id == data["mid"] == probe.reply_parameters.message_id
    assert len(r.rows()) == 1 and not r.room.grants and data["text"] not in str(r.calls)
    llm._completion.assert_not_awaited()
    await terms(r)
    tap = button(r)
    await r.feed(tap)
    await r.feed(tap)
    assert len(r.rows()) == 3 and r.rows()[1]["parent"] == r.rows()[0]["ids"][0]
    assert r.rows()[1]["text"] == data["text"] and r.rows()[2]["parent"] == data["mid"]
    assert await reoffer.repeat(r.runtime, **data) == "already_answered"


async def test_same_display_name_does_not_identify_the_sender(rig):
    data = await setup(rig, sender={"id": 3})
    assert await reoffer.repeat(rig.runtime, **data) == "wrong_author"
    assert not consent.pending(rig.room, 2) and not rig.room.grants
    assert not any(isinstance(c, SendPrivateNotice) for c in rig.calls)
    llm._completion.assert_not_awaited()


@pytest.mark.parametrize(("changes", "result"), [
    ({"sender_chat": channel(CHAT)}, "wrong_author"),
    ({"message_id": 777}, "wrong_source"),
    ({"edit_date": 1}, "wrong_source"),
    ({"is_topic_message": True, "message_thread_id": 23}, "wrong_parent"),
    ({"text": "Изменённый текст"}, "wrong_text"),
])
async def test_author_id_alone_is_not_enough(rig, changes, result):
    data = await setup(rig, source_changes=changes)
    assert await reoffer.repeat(rig.runtime, **data) == result
    assert not consent.pending(rig.room, 2) and not rig.room.grants
    assert not any(isinstance(c, SendPrivateNotice) for c in rig.calls)
    llm._completion.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "wrong_author", "wrong_minute", "wrong_text", "wrong_parent",
                                  "not_owner", "not_member", "granted", "newer", "paused"])
async def test_reoffer_fails_closed(rig, case):
    r = rig
    data = await setup(r, **({"reply_to_message": None} if case == "missing" else {}))
    if case == "wrong_author":
        data["author_id"] = user(2)["first_name"]
    if case == "wrong_minute":
        data["minute"] += 1
    if case == "wrong_text":
        data["text"] = "Подмена"
    if case == "wrong_parent":
        data["parent_text"] = "Не та реплика"
    if case in {"not_owner", "not_member"}:
        excluded = OWNER if case == "not_owner" else 2
        r.bot.get_chat_member.side_effect = lambda chat, uid: (
            r.member(chat, uid) if uid != excluded else SimpleNamespace(status="left"))
    if case == "granted":
        r.store.grant(r.room, 2)
    if case == "newer":
        await r.text("Новая", parent=r.sent[-1][0])
        r.calls.clear()
    if case == "paused":
        r.room.change_presence("paused", r.now)
    assert await reoffer.repeat(r.runtime, **data) != "offered"
    assert not any(isinstance(c, SendPrivateNotice) for c in r.calls)
    assert len(r.rows()) == 1
    if case == "newer":
        assert consent.pending(r.room, 2)["mid"] == r.room.last_mid
    llm._completion.assert_not_awaited()
