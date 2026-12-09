"""Личный чат — обязательная граница для live и offline updates."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot import recovery, session, session_log, users
from bot.middleware import AccessMiddleware


def _message(uid: int, chat_id: int, chat_type: ChatType, message_id: int) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=uid, is_bot=False, first_name="Тест"),
        text="Привет",
    )


@pytest.mark.asyncio
async def test_middleware_accepts_only_sender_private_chat(monkeypatch):
    uid = 42
    monkeypatch.setattr(users, "is_allowed", lambda value: value == uid)
    monkeypatch.setattr(users, "is_owner", lambda value: value == uid)
    handler = AsyncMock()
    middleware = AccessMiddleware()
    user = User(id=uid, is_bot=False, first_name="Тест")

    private = _message(uid, uid, ChatType.PRIVATE, 1)
    await middleware(handler, private, {"event_from_user": user})
    handler.assert_awaited_once()
    handler.reset_mock()

    for chat_type, chat_id in (
        (ChatType.GROUP, -100),
        (ChatType.SUPERGROUP, -101),
        (ChatType.CHANNEL, -102),
        (ChatType.PRIVATE, uid + 1),
    ):
        message = _message(uid, chat_id, chat_type, 2)
        await middleware(handler, message, {"event_from_user": user})
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_middleware_blocks_group_and_inline_callbacks(monkeypatch):
    uid = 42
    monkeypatch.setattr(users, "is_allowed", lambda value: value == uid)
    monkeypatch.setattr(users, "is_owner", lambda value: value == uid)
    handler = AsyncMock()
    middleware = AccessMiddleware()
    user = User(id=uid, is_bot=False, first_name="Тест")

    for message in (
        _message(uid, -100, ChatType.GROUP, 1),
        _message(uid, -101, ChatType.SUPERGROUP, 2),
    ):
        callback = CallbackQuery(
            id="group", from_user=user, chat_instance="test", message=message, data="ask"
        )
        await middleware(handler, callback, {"event_from_user": user})
    inline = CallbackQuery(
        id="inline", from_user=user, chat_instance="test", inline_message_id="inline", data="ask"
    )
    await middleware(handler, inline, {"event_from_user": user})
    handler.assert_not_awaited()

    private = CallbackQuery(
        id="private",
        from_user=user,
        chat_instance="test",
        message=_message(uid, uid, ChatType.PRIVATE, 3),
        data="ask",
    )
    await middleware(handler, private, {"event_from_user": user})
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_offline_backlog_processes_only_private_chat(monkeypatch):
    uid = 42
    monkeypatch.setattr(users, "is_allowed", lambda value: value == uid)
    process_user = AsyncMock()
    monkeypatch.setattr(recovery, "_process_offline_user", process_user)
    updates = [
        Update(update_id=1, message=_message(uid, -100, ChatType.GROUP, 1)),
        Update(update_id=2, message=_message(uid, uid, ChatType.PRIVATE, 2)),
    ]
    bot = SimpleNamespace(get_updates=AsyncMock(side_effect=[updates, []]))
    dispatcher = SimpleNamespace(feed_update=AsyncMock())

    await recovery.process_offline_backlog(bot, dispatcher)

    process_user.assert_awaited_once()
    assert process_user.await_args.args[1] == uid
    assert [message.message_id for message in process_user.await_args.args[2]] == [2]
    dispatcher.feed_update.assert_awaited_once_with(bot, updates[0])


@pytest.mark.asyncio
async def test_direct_offline_processing_rejects_group(monkeypatch):
    monkeypatch.setattr(users, "is_allowed", lambda value: True)
    ensure_layout = Mock()
    monkeypatch.setattr(recovery.vault, "ensure_layout", ensure_layout)

    await recovery._process_offline_user(
        SimpleNamespace(), 42, [_message(42, -100, ChatType.GROUP, 1)]
    )

    ensure_layout.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply_id", "expected_index"), [(11, 0), (22, 1), (99, 1)])
async def test_offline_reply_keeps_session_and_original_message(as_user, monkeypatch, reply_id, expected_index):
    questions = []
    for number, mid in enumerate((11, 22), start=1):
        current = session.start(domain="everyday")
        question = f"Вопрос {number}"
        session.set_question(question, "everyday", q_num=number)
        questions.append(session_log.append_required(session_id=current.id, role="assistant", kind="question",
                                                     text=question, message_id=mid, q_num=number, domain="everyday"))
    expected = questions[expected_index]
    at = datetime(2026, 12, 2, 18, 15, tzinfo=timezone.utc)
    target = _message(as_user, as_user, ChatType.PRIVATE, reply_id)
    message = _message(as_user, as_user, ChatType.PRIVATE, 33).model_copy(update={"reply_to_message": target, "date": at})
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    service = recovery.conversation_service
    monkeypatch.setattr(service, "classify_mood", AsyncMock(return_value={
        "sign": "+", "energy": "low", "direction": "auto", "quality": "радость", "dominance": "low",
    }))
    process = AsyncMock(return_value={"reaction": "Я поняла.", "personality_delta": []})
    monkeypatch.setattr(service, "process_answer", process)
    monkeypatch.setattr(recovery, "_send_payload", AsyncMock())
    await recovery._process_offline_user(SimpleNamespace(), as_user, [message])

    answer, = [e for e in session_log.iter_events() if e["role"] == "user"]
    assert answer["session_id"] == expected["session_id"]
    assert answer["q_num"] == expected["q_num"]
    assert process.await_args.kwargs["question"] == expected["text"]
    assert (answer["telegram_message_id"], answer["reply_to_message_id"]) == (33, reply_id)
    assert datetime.fromisoformat(answer["ts"]) == at
