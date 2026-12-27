"""Ответ на адресную просьбу в группе, включая конкуренцию с sendMessage."""
import asyncio
import logging
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery
from test_group_notices import button, mention
from test_group_notices import rig as notice_rig
from test_groups import CHAT, user

from bot import llm
from bot.groups import consent
from bot.telegram_extras import DeleteNotice, SendPrivateNotice

rig = notice_rig
pytestmark = pytest.mark.asyncio


def feedback(r):
    return [call.text for call in r.calls if isinstance(call, AnswerCallbackQuery)]


async def test_same_question_twice_old_button_and_duplicate(rig, caplog):
    r = rig
    hello = await r.active()
    r.calls.clear()  # Нажатие владельца при подключении группы.
    caplog.set_level(logging.INFO, logger=consent.__name__)
    await r.text("Почему только половина?", parent=hello)
    old = button(r)
    r.now += 94
    latest = await r.text("Почему только половина?", parent=hello)
    current = button(r)
    before = len(r.sent)
    await r.feed(old)
    assert feedback(r) == [consent.CURRENT]
    assert not r.room.grants and not r.room.replies and len(r.rows()) == 1
    llm._completion.assert_not_awaited()
    await r.feed(current)
    await r.feed(current)
    assert feedback(r) == [consent.CURRENT, consent._FEEDBACK["accepted"], consent.STALE]
    assert len(r.sent) == before + 1
    assert r.sent[-1][1]["reply_parameters"].message_id == latest.message_id
    assert len(r.rows()) == 3
    assert "group consent: stale" in caplog.text and "group consent: accepted" in caplog.text
    assert "половина" not in caplog.text and current["callback_query"]["data"].split(":")[1] not in caplog.text


@pytest.mark.parametrize("case", ["ok", "other_id", "superseded", "lost", "expired", "timeout"])
async def test_tap_before_send_returns(rig, monkeypatch, case):
    r = rig
    hello = await r.active()
    r.calls.clear()  # Нажатие владельца при подключении группы.
    arrived, release = asyncio.Event(), asyncio.Event()
    original = r.bot.session.side_effect

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendPrivateNotice) and not arrived.is_set():
            arrived.set()
            await release.wait()
            if case == "lost":
                raise TimeoutError()
            return SimpleNamespace(ephemeral_message_id=76, receiver_user=user(2))
        return await original(bot, method, **kwargs)

    r.bot.session.side_effect = transport
    offer = asyncio.create_task(r.text("Первый", parent=hello, wait=False))
    try:
        async with asyncio.timeout(15):
            await arrived.wait()
            item = r.runtime.notices[CHAT, 2]
            assert item.identifier == 0
            tap = button(r)
            payload = tap["callback_query"]
            payload["message"] = payload["message"].model_copy(update={
                "ephemeral_message_id": 77 if case == "other_id" else 76,
                "receiver_user": user(2),
            })
            if case == "timeout":
                monkeypatch.setattr(consent, "SEND_TIMEOUT", 0.01)
            click = asyncio.create_task(r.feed(tap, wait=False))
            await asyncio.sleep(0)
            assert not click.done() and not r.runtime.locks[CHAT].locked()
            if case == "superseded":
                await r.text("Второй", parent=hello)
                await click
            if case == "expired":
                r.now += consent.TTL
            if case == "timeout":
                await click
                assert feedback(r) == [consent._FEEDBACK["pending"]]
            release.set()
            question, _ = await asyncio.gather(offer, click)
    finally:
        release.set()
        await offer
    await r.drain()
    assert len(feedback(r)) == 1 and feedback(r)[0]
    if case == "ok":
        assert feedback(r)[0] == consent._FEEDBACK["accepted"]
        assert r.sent[-1][1]["reply_parameters"].message_id == question.message_id
        assert len(r.rows()) == 3
    else:
        assert not r.room.grants and len(r.rows()) == 1
        llm._completion.assert_not_awaited()
        if case == "superseded":
            assert r.runtime.notices[CHAT, 2].text == "Второй"
        if case == "timeout":
            await r.feed(tap)
            assert len(r.rows()) == 3


@pytest.mark.parametrize("case", ["transient", "network", "denied", "permanent", "repeat", "revoke"])
async def test_membership_outcome(rig, monkeypatch, caplog, case):
    r = rig
    await r.active()
    r.calls.clear()
    await mention(r)
    tap = button(r)
    original = r.bot.get_chat_member.side_effect
    caplog.set_level(logging.INFO, logger=consent.__name__)
    monkeypatch.setattr(consent, "RETRY_DELAY", 0)
    calls = []

    async def check(chat, uid):
        if uid == 2:
            calls.append(uid)
            if case == "denied":
                return SimpleNamespace(status="left")
            if case == "permanent":
                raise TelegramBadRequest(method=None, message="private-marker")
            if case == "revoke":
                consent.forget(r.runtime, CHAT, uid)
            if case == "repeat" or (case == "transient" and len(calls) == 1):
                raise TimeoutError("private-marker")
            if case == "network" and len(calls) == 1:
                raise TelegramNetworkError(method=None, message="private-marker")
        return original(chat, uid)

    r.bot.get_chat_member.side_effect = check
    await r.feed(tap)
    if case in {"transient", "network"}:
        assert len(calls) == 2 and len(r.rows()) == 3 and len(r.room.grants) == 1
        assert feedback(r) == [consent._FEEDBACK["accepted"]]
        assert "group consent: check_retry" in caplog.text
    else:
        assert len(calls) == (2 if case == "repeat" else 1)
        assert not r.room.grants and not r.room.replies and len(r.rows()) == 1
        llm._completion.assert_not_awaited()
        assert len(feedback(r)) == 1 and feedback(r)[0] != consent._FEEDBACK["accepted"]
        if case == "repeat":
            assert feedback(r)[0] == consent.RETRY
            assert r.runtime.notices[CHAT, 2].text
            r.bot.get_chat_member.side_effect = original
            await r.feed(tap)
            assert len(r.rows()) == 3
    assert "private-marker" not in caplog.text


async def test_ack_after_grant_and_failed_cleanup_does_not_resend(rig):
    r = rig
    await r.active()
    r.calls.clear()
    await mention(r)
    tap = button(r)
    original = r.bot.session.side_effect
    results = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            results.append((method.text, "2" in r.room.grants, len(r.rows())))
            raise ConnectionResetError()
        if isinstance(method, DeleteNotice):
            raise TimeoutError()
        return await original(bot, method, **kwargs)

    r.bot.session.side_effect = transport
    await r.feed(tap)
    await r.feed(tap)
    assert results[0][:2] == (consent._FEEDBACK["accepted"], True)
    assert results[0][2] >= 2 and results[1][0] == consent.STALE
    assert len(r.rows()) == 3 and not r.runtime.notices
