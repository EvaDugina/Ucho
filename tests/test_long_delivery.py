"""Одна длинная реплика в сессии и несколько сообщений Telegram."""
import asyncio
import html
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter

from bot import formatting, session, session_log
from bot.services import deletion_service, diary_delivery, session_messages

VOICE = {"mask": "lunar", "reason": "keep", "replies": 1}


@pytest.mark.asyncio
async def test_poem_in_topic_requires_the_exact_reply():
    bot = SimpleNamespace(send_message=AsyncMock())
    text = "  🎈\n      полетел"
    await session_messages.send_group_part(bot, -123, text, parent=45, thread=23, poem=True)
    args = bot.send_message.await_args
    assert args.args == (-123, text) and args.kwargs["message_thread_id"] == 23
    reply = args.kwargs["reply_parameters"]
    assert reply.message_id == 45 and reply.allow_sending_without_reply is False
    entity, = args.kwargs["entities"]
    assert entity.type == "pre" and entity.length == len(text) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [True, False])
async def test_entity_crossing_boundary(as_user, interrupt):
    session.start()
    text = "🐈 " + "я" * 3980 + "<&*_😀" * 60 + "\u2028вторая\u2029строка"
    span = dict(type="spoiler", text="<&*_😀" * 60)
    ranges = formatting.resolve(text, [span], "reaction")
    send = AsyncMock(side_effect=[SimpleNamespace(message_id=11),
                                  asyncio.CancelledError() if interrupt else SimpleNamespace(message_id=12)])
    try:
        await session_messages.send_question(
            SimpleNamespace(send_message=send), as_user, q_num=1, text=text, plain=True,
            metadata={"mode": "reaction", "entities": ranges})
        assert not interrupt
    except asyncio.CancelledError:
        assert interrupt
    chunks = [call.args[1] for call in send.await_args_list]
    assert len(chunks) == 2 and "".join(chunks) == text
    for call, expected in zip(send.await_args_list, formatting.per_part(chunks, ranges)):
        assert call.kwargs["parse_mode"] is None
        assert call.kwargs["entities"] == formatting.telegram(expected)
    row, = session_log.iter_events()
    assert row["text"] == (chunks[0] if interrupt else text)
    assert row["metadata"]["entities"] == formatting.prefix({"entities": ranges}, row["text"])["entities"]


def test_split_keeps_paragraphs_and_trailing_newline():
    first = "я" * 3550 + "\n"
    assert session_messages.split_for_telegram(first + "б" * 500) == [first, "б" * 500]
    text = "т" * 4000 + "\n"
    chunks = session_messages.split_for_telegram(text)
    assert "".join(chunks) == text and all(chunk.strip() for chunk in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("plain", [False, True])
async def test_multipart_session_is_one_reply(as_user, plain):
    original = session.start()
    text = 'Два вопроса? Ещё один?\n<&>" 😀' * 390
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(1, 20)]))
    sent = await session_messages.send_question(
        bot, as_user, q_num=7, domain="work", text=text, plain=plain, metadata={"voice": VOICE},
    )
    assert sent.message_id == 1
    chunks = [call.args[1] for call in bot.send_message.await_args_list]
    assert len(chunks) > 1 and all(len(s.encode("utf-16-le")) <= 8000 for s in chunks)
    if not plain:
        assert chunks[0].startswith("Q7 · ") and all(s.startswith("<code>") for s in chunks[1:])
        chunks = [s.partition("<code>")[2].removesuffix("</code>") for s in chunks]
    assert "".join(map(html.unescape, chunks)) == text
    event, = session_log.iter_events()
    assert event["text"] == text and event["q_num"] == 7 and event["telegram_message_id"] == 1
    assert event["telegram_message_ids"] == deletion_service.collect_chat_message_ids() == list(range(1, len(chunks) + 1))
    assert original.voice_replies == 1
    session.start()
    resumed = await session.for_reply(len(chunks))
    assert resumed.id == original.id and resumed.last_question == text and resumed.voice_replies == 1


@pytest.mark.asyncio
async def test_interrupted_message_keeps_only_confirmed_part(as_user):
    current = session.start()
    send = AsyncMock(side_effect=[SimpleNamespace(message_id=19), asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await session_messages.send_question(
            SimpleNamespace(send_message=send), as_user, q_num=7, plain=True, text="я" * 6000,
            metadata={"voice": VOICE},
        )
    event, = session_log.iter_events()
    assert event["text"] == send.await_args_list[0].args[1]
    assert event["metadata"] == {"partial": True}
    assert current.voice_replies == 0
    assert deletion_service.collect_chat_message_ids() == [19]


@pytest.mark.asyncio
async def test_manual_reply_resumes_from_first_unconfirmed_chunk(as_user, monkeypatch):
    text = "😀" * 4001
    margin = AsyncMock(return_value=text)
    monkeypatch.setattr(diary_delivery, "margin", margin)
    send = AsyncMock(side_effect=[
        SimpleNamespace(message_id=21), TelegramRetryAfter(method=None, message="wait", retry_after=2),
        SimpleNamespace(message_id=22), SimpleNamespace(message_id=23),
    ])
    bot = SimpleNamespace(send_message=send)
    with pytest.raises(TelegramRetryAfter):
        await diary_delivery.send_manual_reply(bot, as_user, 5, kind="margins")
    assert deletion_service.collect_chat_message_ids() == [21]
    await diary_delivery.send_manual_reply(bot, as_user, 5, kind="margins")
    await diary_delivery.send_manual_reply(bot, as_user, 5, kind="margins")
    margin.assert_awaited_once()
    parts = [call.args[1] for call in send.await_args_list]
    assert parts == ["😀" * 2000] * 3 + ["😀"]
    slot, = diary_delivery._load_state()[1]["manual"].values()
    assert slot["status"] == "sent" and slot["text"] == text
    assert deletion_service.collect_chat_message_ids() == [21, 22, 23]
