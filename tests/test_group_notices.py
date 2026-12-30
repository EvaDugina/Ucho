"""Адресная просьба до согласия и восстановление принятого вопроса."""

import pytest
from aiogram.types import Message
from test_groups import CHAT, channel, make_rig, user

from bot import formatting, llm
from bot.groups import consent
from bot.llm_schema import Completion
from bot.telegram_extras import CheckOriginal, PrivateReminder, SendPrivateNotice

pytestmark = pytest.mark.asyncio


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = make_rig(tmp_path, monkeypatch)
    r.calls = []
    r.originals = {}
    r.edit_probe = lambda probe: probe
    text = r.text

    async def fake_message(*args, **kwargs):
        msg = await text(*args, **kwargs)
        if msg.chat.id == CHAT:
            r.originals[msg.message_id] = msg
        return msg

    r.text = fake_message

    async def telegram(bot, method, **kwargs):
        r.calls.append(method)
        if isinstance(method, (CheckOriginal, SendPrivateNotice, PrivateReminder)):
            uid = method.ephemeral_message_parameters["receiver_user_id"]
            probe = Message.model_validate(dict(message_id=0, ephemeral_message_id=len(r.calls), date=r.now,
                                                chat=channel(CHAT), receiver_user=user(uid)))
            if isinstance(method, CheckOriginal):
                original = r.originals.get(method.reply_parameters.message_id)
                return r.edit_probe(probe.model_copy(update={"reply_to_message": original}))
            return probe
        return True
    r.bot.session.side_effect = telegram
    return r


async def mention(r, text="Скажи 🐈 @LISA_test_bot сейчас", uid=2, **kwargs):
    target = "@LISA_test_bot"
    entity = dict(type="mention", offset=formatting.units(text[:text.index(target)]), length=len(target))
    return await r.text(text, uid=uid, entities=[entity], **kwargs)


def target(r, uid=2):
    message = next(m for m in r.calls if isinstance(m, SendPrivateNotice)
                   and m.ephemeral_message_parameters["receiver_user_id"] == uid)
    return message.caption_entities[0].url


def card_tap(r, uid=2):
    method = next(m for m in reversed(r.calls) if isinstance(m, SendPrivateNotice)
                  and m.ephemeral_message_parameters["receiver_user_id"] == uid)
    msg = Message.model_validate(dict(
        chat=channel(CHAT), date=r.now, from_user=user(1), message_id=0,
        ephemeral_message_id=r.calls.index(method) + 1, receiver_user=user(uid),
        is_topic_message=bool(method.message_thread_id), message_thread_id=method.message_thread_id,
        reply_to_message=r.originals[method.reply_parameters.message_id],
        reply_markup=method.reply_markup, caption=method.caption,
    ))
    return {"callback_query": {"id": str(r.n), "from": user(uid), "chat_instance": "g",
                               "message": msg, "data": method.reply_markup.inline_keyboard[0][0].callback_data}}


async def terms(r, uid=2, url=None):
    payload = (url or target(r, uid)).split("?start=")[1]
    await r.text("/start " + payload, uid=uid, chat=uid)
    return r.sent[-1][0]


def button(r, uid=2):
    panel = next(m for m, _ in reversed(r.sent) if m.chat.id == uid)
    data = panel.reply_markup.inline_keyboard[0][0].callback_data
    return {"callback_query": {"id": str(r.n), "from": user(uid), "chat_instance": "g",
                               "message": panel, "data": data}}


@pytest.mark.parametrize("topic_flag", [False, None])
async def test_non_forum_reply_chain_accepts_private_confirmation_once(rig, topic_flag):
    hello = await rig.active()
    msg = await rig.text("Ты жестока", parent=hello, message_thread_id=hello.message_id, is_topic_message=topic_flag)
    notice = rig.calls[-1]
    assert notice.message_thread_id is None and notice.has_spoiler
    assert notice.reply_parameters.message_id == msg.message_id
    assert not notice.reply_parameters.allow_sending_without_reply
    assert notice.ephemeral_message_parameters == {"receiver_user_id": 2}
    assert notice.caption == ("Я уже собралась ответить, а спросить забыла. Позволишь ли ты мне увидеть "
                              "и помнить твои слова? Господи, ведь сейчас я слепа как старуха!")
    [[key]] = notice.reply_markup.inline_keyboard
    assert key.text == "Разрешить" and not key.url and key.callback_data
    assert len(key.callback_data.encode()) <= 64
    entity, = notice.caption_entities
    assert entity.type == "text_link" and entity.extract_from(notice.caption) == "увидеть и помнить"
    assert len(entity.url.split("?start=")[1]) <= 64
    panel = await terms(rig)
    assert panel.text == consent.TERMS.format(title=rig.room.title)
    [[key]] = panel.reply_markup.inline_keyboard
    assert key.text == "Разрешить" and key.callback_data and not key.url
    assert not rig.room.grants and len(rig.rows()) == 1
    llm._completion.assert_not_awaited()
    tap = button(rig)
    await rig.feed(tap)
    await rig.feed(tap)
    assert [r["kind"] for r in rig.rows()[1:]] == ["direct", "reply"]
    assert rig.sent[-1][1]["reply_parameters"].message_id == msg.message_id
    assert not rig.sent[-1][1].get("message_thread_id")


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
    await terms(rig)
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
    old = await terms(r)
    current = await mention(r, is_topic_message=True, message_thread_id=44)
    method = r.calls[-1]
    assert isinstance(method, PrivateReminder)
    assert method.text == "Ты не позволил мне видеть и помнить твои слова."
    assert not getattr(method, "reply_markup", None) and method.link_preview_options.is_disabled
    entity, = method.entities
    assert entity.type == "text_link" and entity.extract_from(method.text) == "видеть и помнить"
    assert entity.url == target(r)
    assert method.ephemeral_message_parameters == {"receiver_user_id": 2}
    assert method.message_thread_id == 44 and method.reply_parameters.message_id == current.message_id
    assert "Первый секрет" not in str(r.calls) and current.text not in str(r.room)
    assert len(r.rows()) == 1 and not r.room.replies and not r.room.grants
    llm._completion.assert_not_awaited()
    r.now += 15
    later = await r.text("Чужая реплика", uid=3)
    assert r.calls[-1] is method
    await r.press(old, uid=2)
    await r.press(old, uid=2)
    assert [row["text"] for row in r.rows()[1:]] == [current.text, "Ответ Лизы"]
    assert r.room.last_mid == later.message_id and r.room.last_at == r.now
    assert r.sent[-1][1]["reply_parameters"].message_id == current.message_id
    assert r.sent[-1][1]["message_thread_id"] == 44
    assert not consent.pending(r.room, 2)
    await mention(r)
    assert len(r.rows()) == 5
    r.store.revoke(r.room, 2)
    old_link = target(r)
    await mention(r)
    assert isinstance(r.calls[-1], SendPrivateNotice)
    assert r.calls[-1].caption_entities[0].url != old_link
    before = len(r.sent)
    await terms(r, url=old_link)
    assert len(r.sent) == before and not r.room.grants


@pytest.mark.parametrize("why", ["demote", "leave", "wrong_id", "other_receiver", "pause", "reinvite", "stale"])
async def test_invalid_notice_never_grants(rig, why):
    r = rig
    await r.active()
    await mention(r)
    await terms(r)
    yes = button(r)
    if why == "demote":
        r.status[CHAT] = "member"
    if why == "leave":
        await r.join("left", uid=2)
    if why == "pause":
        r.room.change_presence("paused", r.now)
        r.store.save(r.room)
        r.room.change_presence("active", r.now)
    if why == "other_receiver":
        yes["callback_query"]["from"] = user(3)
    if why == "wrong_id":
        yes["callback_query"]["message"] = yes["callback_query"]["message"].model_copy(update={"message_id": 999})
    if why == "reinvite":
        await r.join("left")
        await r.active()
    if why == "stale":
        await terms(r)
    await r.feed(yes)
    assert not r.room.grants and not r.room.replies and not any(row["uid"] for row in r.rows())
    llm._completion.assert_not_awaited()


async def test_consent_does_not_merge_users_or_granted_requests(rig):
    r = rig
    hello = await r.active()
    r.room.change_presence("quiet", r.now)
    await r.text("Первый", parent=hello)
    await r.text("Второй", uid=3, parent=hello)
    old = await terms(r)
    await r.text("Ещё раз", parent=hello)
    await r.press(await terms(r, uid=3), uid=3)
    assert consent.pending(r.room, 2)
    await r.press(old, uid=2)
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
    assert not consent.pending(r.room, 2)["offered"] and len(r.sent) == count and len(r.rows()) == 1


@pytest.mark.parametrize("after_raw", [False, True])
async def test_approved_question_survives_stop(rig, monkeypatch, after_raw):
    r = rig
    await r.active()
    msg = await mention(r)
    await terms(r)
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
