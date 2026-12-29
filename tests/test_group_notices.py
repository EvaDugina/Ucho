"""Адресная просьба до согласия и восстановление принятого вопроса."""
from types import SimpleNamespace

import pytest
from aiogram.types import Message
from test_groups import CHAT, channel, make_rig, user

from bot import formatting, llm
from bot.groups import consent
from bot.llm_schema import Completion
from bot.telegram_extras import DeleteNotice, SendPrivateNotice

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = make_rig(tmp_path, monkeypatch)
    r.calls = []

    async def telegram(bot, method, **kwargs):
        r.calls.append(method)
        if isinstance(method, SendPrivateNotice):
            return SimpleNamespace(ephemeral_message_id=len(r.calls))
        return True
    r.bot.session.side_effect = telegram
    return r


async def mention(r, text="Скажи 🐈 @LISA_test_bot сейчас", uid=2, **kwargs):
    target = "@LISA_test_bot"
    entity = dict(type="mention", offset=formatting.units(text[:text.index(target)]), length=len(target))
    return await r.text(text, uid=uid, entities=[entity], **kwargs)


def button(r, action="yes", uid=2):
    item = r.runtime.notices[CHAT, uid]
    msg = Message.model_validate(dict(message_id=0, ephemeral_message_id=item.identifier,
                                      chat=channel(CHAT), date=r.now, from_user=user(1),
                                      message_thread_id=item.thread or None, is_topic_message=bool(item.thread),
                                      caption=item.content()["caption"]))
    return {"callback_query": {"id": str(r.n), "from": user(uid), "chat_instance": "g",
                               "message": msg, "data": f"notice:{item.nonce}:{action}"}}


@pytest.mark.parametrize("topic_flag", [False, None])
async def test_non_forum_reply_chain_accepts_photo_button_once(rig, topic_flag):
    hello = await rig.active()
    msg = await rig.text("Ты жестока", parent=hello, message_thread_id=hello.message_id)
    notice = rig.calls[-1]
    assert notice.message_thread_id is None and notice.has_spoiler
    assert notice.reply_parameters.message_id == msg.message_id
    assert not notice.reply_parameters.allow_sending_without_reply
    assert notice.ephemeral_message_parameters == {"receiver_user_id": 2}
    assert not rig.room.grants and len(rig.rows()) == 1
    llm._completion.assert_not_awaited()
    tap = button(rig)
    payload = tap["callback_query"]
    payload["message"] = payload["message"].model_copy(update={
        "is_topic_message": topic_flag, "message_thread_id": msg.message_id,
        "reply_to_message": msg, "receiver_user": user(2),
    })
    await rig.feed(tap)
    await rig.feed(tap)
    assert [r["kind"] for r in rig.rows()[1:]] == ["direct", "reply"]
    assert rig.sent[-1][1]["reply_parameters"].message_id == msg.message_id
    assert not rig.sent[-1][1].get("message_thread_id")


@pytest.mark.parametrize(("topic", "number"), [(True, 30), (False, 20), (None, None)])
async def test_forum_cannot_grant_from_another_topic(rig, topic, number):
    await rig.active()
    await mention(rig, is_topic_message=True, message_thread_id=20)
    payload = button(rig)["callback_query"]
    payload["message"] = payload["message"].model_copy(update={
        "is_topic_message": topic, "message_thread_id": number,
    })
    await rig.feed({"callback_query": payload})
    assert not rig.room.grants and len(rig.rows()) == 1
    llm._completion.assert_not_awaited()


async def test_quote_after_grant_uses_only_the_latest_message(rig):
    hello = await rig.active()
    await rig.text("Мимо", parent=hello)
    in_topic = hello.model_copy(update={"message_thread_id": 20, "is_topic_message": True})
    msg = await rig.text("🍏 Рядом и рядом", parent=in_topic, is_topic_message=True, message_thread_id=20,
                         entities=[dict(type="italic", offset=11, length=5)])
    llm._completion.assert_not_awaited()
    llm._completion.side_effect = [
        Completion('{"mask":"plain"}', "stub"),
        Completion('{"text":"Побудь.","mood":"тихо","quote":{"text":"рядом"}}', "stub"),
    ]
    await rig.feed(button(rig))
    sent, options = rig.sent[-1]
    params = options["reply_parameters"]
    assert sent.text == "Побудь." and options["message_thread_id"] == 20
    assert params.message_id == msg.message_id and not params.allow_sending_without_reply
    assert params.quote == "рядом" and params.quote_position == 11
    assert params.quote_entities[0].type == "italic" and params.quote_entities[0].offset == 0
    assert rig.rows()[-1]["quote_range"] == [11, 5]
    rig.store.revoke(rig.room, 2)
    assert "рядом" not in str(rig.rows())


async def test_last_across_topics_and_one_answer(rig):
    r = rig
    hello = await r.active()
    await r.text("Первый секрет", parent=hello)
    old = button(r)
    current = await mention(r, is_topic_message=True, message_thread_id=44)
    yes = button(r)
    assert isinstance(r.calls[-2], DeleteNotice)
    method = r.calls[-1]
    assert method.ephemeral_message_parameters == {"receiver_user_id": 2}
    assert method.message_thread_id == 44 and method.reply_parameters.message_id == current.message_id
    assert "Первый секрет" not in str(r.calls) and current.text not in str(r.room)
    assert len(r.rows()) == 1 and not r.room.replies and not r.room.grants
    llm._completion.assert_not_awaited()
    r.now += 15
    later = await r.text("Чужая реплика", uid=3)
    await r.feed(old)
    await r.feed({"callback_query": dict(yes["callback_query"], **{"from": user(3)})})
    await r.feed(button(r, "info"))
    await r.feed(button(r, "no"))
    assert not r.room.grants
    await r.feed(yes)
    await r.feed(yes)
    assert [row["text"] for row in r.rows()[1:]] == [current.text, "Ответ Лизы"]
    assert r.room.last_mid == later.message_id and r.room.last_at == r.now
    assert r.sent[-1][1]["reply_parameters"].message_id == current.message_id
    assert r.sent[-1][1]["message_thread_id"] == 44
    assert not r.runtime.notices
    await mention(r)
    assert len(r.rows()) == 5
    r.store.revoke(r.room, 2)
    await mention(r)
    assert (CHAT, 2) in r.runtime.notices


@pytest.mark.parametrize("why", ["expired", "demote", "restart", "leave", "wrong_id", "other_receiver", "pause"])
async def test_invalid_notice_never_grants(rig, why):
    r = rig
    await r.active()
    await mention(r)
    yes = button(r)
    if why == "expired":
        r.now += consent.TTL
    if why == "demote":
        r.status[CHAT] = "member"
    if why == "restart":
        r.start()
    if why == "leave":
        await r.join("left", uid=2)
    if why == "pause":
        r.room.change_presence("paused", r.now)
    if why == "other_receiver":
        yes["callback_query"]["message"] = yes["callback_query"]["message"].model_copy(
            update={"receiver_user": user(3)})
    if why == "wrong_id":
        yes["callback_query"]["message"] = yes["callback_query"]["message"].model_copy(
            update={"ephemeral_message_id": 999})
    await r.feed(yes)
    assert not r.room.grants and not r.room.replies and len(r.rows()) == 1
    llm._completion.assert_not_awaited()


async def test_consent_does_not_merge_users_or_granted_requests(rig):
    r = rig
    hello = await r.active()
    r.room.change_presence("quiet", r.now)
    await r.text("Первый", parent=hello)
    await r.text("Второй", uid=3, parent=hello)
    old = button(r)
    await r.text("Ещё раз", parent=hello)
    await r.feed(old)
    assert not r.room.grants
    await r.feed(button(r, uid=3))
    assert (CHAT, 2) in r.runtime.notices
    await r.feed(button(r))
    await r.text("Затем", parent=hello, wait=False)
    await r.text("И ещё", parent=hello)
    assert [row["text"] for row in r.rows() if row["uid"]] == ["Второй", "Ещё раз", "Затем", "И ещё"]
    assert len([row for row in r.rows() if row["kind"] == "reply"]) == 4


async def test_no_public_fallback(rig):
    r = rig
    await r.active("member")
    count = len(r.sent)
    r.calls.clear()
    await mention(r)
    assert not r.calls
    await r.join()
    await r.text("не сущность @lisa_test_bot")
    await mention(r, "/unknown @LISA_test_bot")
    assert not r.calls
    r.bot.session.side_effect = TimeoutError
    await mention(r)
    assert not r.runtime.notices and len(r.sent) == count and len(r.rows()) == 1


@pytest.mark.parametrize("after_raw", [False, True])
async def test_approved_question_survives_stop(rig, monkeypatch, after_raw):
    r = rig
    await r.active()
    msg = await mention(r)
    original = r.store.append

    def fail(*args, **kwargs):
        if after_raw:
            original(*args, **kwargs)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(r.store, "append", fail)
        with pytest.raises(OSError):
            await r.feed(button(r))
    for _ in range(2):
        r.start()
        assert [row["text"] for row in r.rows()[1:]] == [msg.text]
        job, = r.room.replies
        assert job["mid"] == msg.message_id and "_accepted" not in r.room.panels
