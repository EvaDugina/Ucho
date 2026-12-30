"""Обе кнопки согласия на реальном маршруте aiogram."""
import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from mvp_harness import dispatcher
from test_group_notices import button, card_tap, mention, target, terms
from test_group_notices import rig as notice_rig
from test_groups import CHAT, channel, user
from test_preflight_boundaries import dm
from test_preflight_boundaries import separate_vault as separate_vault

from bot import config, llm, recovery
from bot.groups import consent
from bot.telegram_extras import CheckOriginal, PrivateReminder, SendPrivateNotice

rig = notice_rig
pytestmark = pytest.mark.asyncio


async def test_card_accepts_latest_without_start_even_after_restart(rig):
    r = rig
    hello = await r.active()
    await r.text("Первый секрет", parent=hello, message_thread_id=hello.message_id)
    tap = card_tap(r)
    await r.runtime.shutdown()
    r.start()
    r.now += 86400 * 365
    last = await mention(r, is_topic_message=True, message_thread_id=35)
    await r.text("Чужая реплика", uid=3)
    assert len(r.rows()) == 1 and not r.room.grants
    assert last.text not in str(r.store.load(CHAT))
    llm._completion.assert_not_awaited()
    await asyncio.gather(r.feed(tap), r.feed(tap))
    assert [row["text"] for row in r.rows()[1:]] == [last.text, "Ответ Лизы"]
    assert r.rows()[-1]["parent"] == last.message_id and r.rows()[-1]["thread"] == 35
    assert set(r.store.load(CHAT).grants) == {"2"} and not consent.pending(r.room, 2)
    assert not [m for m, _ in r.sent if m.chat.id == 2]
    assert "Первый секрет" not in str(llm._completion.await_args_list)
    assert sum(isinstance(c, CheckOriginal) for c in r.calls) == 1


@pytest.mark.parametrize("first", ["card", "private"])
async def test_one_consent_for_both_buttons(rig, first):
    r = rig
    await r.active()
    await mention(r)
    await terms(r)
    taps = [card_tap(r), button(r)]
    if first == "private":
        taps.reverse()
    assert not r.room.grants
    await asyncio.gather(*(r.feed(tap) for tap in taps))
    assert [e["kind"] for e in r.rows()[1:]] == ["direct", "reply"]
    assert sum(isinstance(c, CheckOriginal) for c in r.calls) == 1
    r.store.revoke(r.room, 2)
    await mention(r)
    for tap in taps:
        await r.feed(tap)
    assert not r.room.grants and consent.pending(r.room, 2)


@pytest.mark.parametrize("case", ["uid", "receiver", "chat", "author", "identifier", "topic",
                                  "parent", "private", "nonce", "pause", "left", "new_invite"])
async def test_unrelated_card_cannot_confirm(rig, case):
    r = rig
    await r.active()
    original = await mention(r, is_topic_message=True, message_thread_id=7)
    tap = card_tap(r)
    q = tap["callback_query"]
    msg = q["message"]
    changes = {
        "receiver": {"receiver_user": user(3)},
        "chat": {"chat": msg.chat.model_copy(update={"id": CHAT - 1})},
        "private": {"chat": msg.chat.model_validate(channel(2))},
        "author": {"from_user": original.from_user},
        "identifier": {"ephemeral_message_id": msg.ephemeral_message_id + 1},
        "topic": {"message_thread_id": 8},
        "parent": {"reply_to_message": original.model_copy(update={"message_id": 12345})},
    }
    q["message"] = msg.model_copy(update=changes.get(case, {}))
    if case == "uid":
        q["from"] = user(3)
    if case == "nonce":
        q["data"] = "notice:other:accept"
    if case == "pause":
        r.room.change_presence("paused", r.now)
    if case == "left":
        await r.join("left", uid=2)
    if case == "new_invite":
        await r.join("left")
        await r.active()
    await r.feed(tap)
    assert not r.room.grants and not r.room.replies
    assert not any(isinstance(c, CheckOriginal) for c in r.calls)
    llm._completion.assert_not_awaited()


@pytest.mark.parametrize("via", ["photo", "reminder", "panel"])
async def test_durable_link_and_details(rig, via):
    r = rig
    hello = await r.active()
    await r.text("Первый вопрос", parent=hello)
    url = target(r)
    await r.runtime.shutdown()
    r.now += 365 * 86400
    r.start()
    await mention(r)
    latest = await r.text("Последний вопрос", parent=hello)
    reminders = [m for m in r.calls if isinstance(m, PrivateReminder)]
    assert len(reminders) == 2 and all(m.entities[0].url == url for m in reminders)
    assert sum(isinstance(m, SendPrivateNotice) for m in r.calls) == 1
    assert not r.room.grants and "вопрос" not in str(r.store.load(CHAT))
    count = len(r.sent)
    await terms(r, uid=3, url=url)
    assert len(r.sent) == count
    panel = await terms(r, url=url if via != "reminder" else reminders[-1].entities[0].url)
    assert panel.chat.id == 2 and "/start g_mine" in panel.text
    assert config.LLM_PROVIDER_NAME not in panel.text and "администратор" not in panel.text.lower()
    assert r.store.is_service(2, panel.message_id)
    detail, = r.sent[-1][1]["entities"]
    assert detail.extract_from(panel.text) == "данные вашего профиля Telegram"
    info = await terms(r, url=detail.url)
    assert config.LLM_PROVIDER_NAME in info.text and "черновик" in info.text
    await r.press(info, uid=2)
    new = r.sent[-1][0]
    assert new.text == panel.text
    await r.press(panel, uid=2)
    assert not r.room.grants
    llm._completion.assert_not_awaited()
    if via == "panel":
        r.start()
    await r.press(new, uid=2)
    assert [row["text"] for row in r.rows()[1:]] == [latest.text, "Ответ Лизы"]
    assert "Первый вопрос" not in str(llm._completion.await_args_list)
    assert r.rows()[-1]["parent"] == latest.message_id


@pytest.mark.parametrize("why", ["edited", "deleted", "unavailable", "forward", "wrong_sender", "wrong_room",
                                 "wrong_mid", "wrong_time", "wrong_receiver", "wrong_thread", "wrong_parent"])
async def test_missing_original_does_not_fall_back_or_revoke(rig, why):
    r = rig
    hello = await r.active()
    await r.text("Старый секрет", parent=hello)
    latest = await mention(r, is_topic_message=True, message_thread_id=11)
    panel = await terms(r)

    def change(probe):
        assert probe.receiver_user["id"] == 2
        if why == "unavailable":
            raise TimeoutError
        if why == "wrong_receiver":
            return probe.model_copy(update={"receiver_user": user(3)})
        changes = {
            "edited": {"edit_date": latest.date},
            "forward": {"is_automatic_forward": True},
            "wrong_room": {"chat": hello.chat.model_copy(update={"id": CHAT - 1})},
            "wrong_sender": {"from_user": hello.from_user},
            "wrong_mid": {"message_id": hello.message_id},
            "wrong_time": {"date": latest.date.replace(year=2025)},
            "wrong_thread": {"message_thread_id": 10},
            "wrong_parent": {"reply_to_message": hello},
        }
        msg = None if why == "deleted" else latest.model_copy(update=changes[why])
        return probe.model_copy(update={"reply_to_message": msg})

    r.edit_probe = change
    await r.press(panel, uid=2)
    await r.press(panel, uid=2)
    assert "2" in r.room.grants and not consent.pending(r.room, 2)
    assert len(r.rows()) == 1 and not r.room.replies
    llm._completion.assert_not_awaited()
    assert r.sent[-1][0].chat.id == 2 and consent.REPEAT in r.sent[-1][0].text
    await r.text("Повторяю", parent=hello)
    assert [row["text"] for row in r.rows()[1:]] == ["Повторяю", "Ответ Лизы"]


@pytest.mark.parametrize("failure", ["once", "always", "left", "invalidated"])
async def test_membership_rechecked_at_confirmation(rig, failure, monkeypatch):
    r = rig
    await r.active()
    await mention(r)
    panel = await terms(r)
    monkeypatch.setattr(consent, "RETRY_DELAY", 0)
    checks = []

    def member(chat, uid):
        value = r.member(chat, uid)
        if uid == 2:
            checks.append(uid)
            if failure == "always" or (failure == "once" and len(checks) == 1):
                raise TimeoutError
            if failure == "invalidated":
                consent.forget(r.runtime, CHAT, uid)
            if failure == "left":
                value.status = "left"
        return value

    r.bot.get_chat_member.side_effect = member
    await r.press(panel, uid=2)
    if failure == "once":
        assert len(checks) == 2 and len(r.rows()) == 3
    else:
        assert len(r.rows()) == 1 and not r.room.grants and not r.room.replies
        assert not any(isinstance(c, CheckOriginal) for c in r.calls)
        if failure == "always":
            assert len(checks) == 2 and consent.RETRY in r.sent[-1][0].text
            r.bot.get_chat_member.side_effect = r.member
            await r.press(panel, uid=2)
            assert len(r.rows()) == 3


async def test_duplicate_grant_and_legacy_card(rig, caplog):
    r = rig
    caplog.set_level(logging.INFO, logger=consent.__name__)
    hello = await r.active()
    await r.text("Скрытое обращение", parent=hello)
    await terms(r)
    tap = button(r)
    await r.feed({"callback_query": dict(tap["callback_query"], data="notice:legacy:yes", message=hello)})
    assert not r.room.grants
    await asyncio.gather(r.feed(tap), r.feed(tap))
    assert len(r.rows()) == 3 and len(r.room.grants) == 1
    assert sum(isinstance(c, CheckOriginal) for c in r.calls) == 1
    assert "Скрытое обращение" not in caplog.text and target(r) not in caplog.text


async def test_two_fast_messages_produce_one_card(rig):
    r = rig
    hello = await r.active()
    await asyncio.gather(r.text("Один", parent=hello), r.text("Два", parent=hello))
    assert [type(c) for c in r.calls if isinstance(c, (SendPrivateNotice, PrivateReminder))] == [
        SendPrivateNotice, PrivateReminder]
    await r.press(await terms(r), uid=2)
    assert [row["text"] for row in r.rows()[1:]] == ["Два", "Ответ Лизы"]


@pytest.mark.parametrize("direct", [True, False])
async def test_offline_start_and_confirmation_wait_for_replay(rig, monkeypatch, direct):
    from bot.services import returns

    r = rig
    hello = await r.active()
    await r.text("До перезапуска", parent=hello)
    r.start()
    r.runtime.replaying = True
    dp = dispatcher(r)
    monkeypatch.setattr(returns, "finish", AsyncMock())
    link = dm(2, 800, "/start " + target(r).split("?start=")[1])
    r.bot.get_updates = AsyncMock(side_effect=[[link], []])
    assert await recovery.process_offline_backlog(r.bot, dp)
    assert not r.room.grants and "последнего обращения" in r.sent[-1][0].text
    last = await r.text("При перезапуске", parent=hello)
    tap = Update.model_validate(dict(update_id=802, **(card_tap(r) if direct else button(r))))
    r.bot.get_updates = AsyncMock(side_effect=[[tap, tap], []])
    assert await recovery.process_offline_backlog(r.bot, dp)
    assert len(r.room.replies) == 1 and r.room.replies[0]["mid"] == last.message_id
    llm._completion.assert_not_awaited()
    r.runtime.replaying = False
    await r.tick()
    assert [row["text"] for row in r.rows()[1:]] == [last.text, "Ответ Лизы"]
