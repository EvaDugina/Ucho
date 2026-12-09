import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import diary, handlers, recovery, session, session_log, telegram_ids, userctx, users, vault
from bot.services import deletion_service
from deploy import bind_legacy_bot


@pytest.fixture
def diary_root(as_user, tmp_path, monkeypatch):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path)
    monkeypatch.setattr(session, "VAULT_PATH", tmp_path)
    vault.ensure_layout()
    return as_user


def question(text, mid):
    current = session.start(domain="everyday")
    session.set_question(text, "everyday", q_num=1)
    session_log.append_required(session_id=current.id, role="assistant", kind="question",
                                text=text, message_id=mid, q_num=1, domain="everyday")
    return current.id


@pytest.mark.asyncio
async def test_legacy_binding_is_explicit_and_write_once(diary_root, monkeypatch):
    original = question("Вопрос из прежней версии", 42)
    path, = vault.sessions_dir().glob("*.jsonl")
    row = json.loads(path.read_text("utf-8"))
    del row["telegram_bot_id"]
    path.write_text(json.dumps(row) + "\n", "utf-8")
    before = path.read_bytes()
    assert session_log.find_session_by_message_id(42) is None
    client = AsyncMock()
    client.__aenter__.return_value.get_me.return_value = SimpleNamespace(id=1, username="OldBot")
    monkeypatch.setattr(bind_legacy_bot, "create_bot", lambda: client)
    with pytest.raises(ValueError):
        await bind_legacy_bot.bind("OtherBot")
    await bind_legacy_bot.bind("@OldBot")
    await bind_legacy_bot.bind("oldbot")
    assert session_log.find_session_by_message_id(42) == original
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "1:rotated")
    assert session_log.find_session_by_message_id(42) == original
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    assert session_log.find_session_by_message_id(42) is None
    with pytest.raises(ValueError):
        telegram_ids.bind_legacy(2)
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("target_id", [42, 99])
async def test_reply_scoped_to_bot_after_restart(diary_root, monkeypatch, target_id, offline):
    # Старый бот последним записал оба номера. Один существует и в новом чате.
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    new = question("Новая тема", 42)
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "1:old")
    old = question("Старая тема", 42)
    session_log.append_required(session_id=old, role="user", kind="answer", text="Старый ответ",
                                message_id=99)
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    active = question("Текущая тема", 11)
    session._active.pop(diary_root)
    session.restore_all(only_uid=diary_root)
    addressed = SimpleNamespace(message_id=target_id)
    msg = SimpleNamespace(text="Новая запись", message_id=101, reply_to_message=addressed,
                          date=datetime.now(timezone.utc), bot=None, chat=SimpleNamespace(id=diary_root))
    service = handlers.conversation_service
    monkeypatch.setattr(service, "classify_mood", AsyncMock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(service, "process_answer", AsyncMock(return_value={"reaction": "Я поняла.", "personality_delta": []}))
    if offline:
        monkeypatch.setattr(recovery, "_send_payload", AsyncMock())
        monkeypatch.setattr(users, "is_allowed", lambda uid: uid == diary_root)
        monkeypatch.setattr(recovery, "is_private_user_chat", lambda *_: True)
        await recovery._process_offline_user(None, diary_root, [msg])
    else:
        monkeypatch.setattr(handlers, "_send_payload", AsyncMock())
        await handlers.on_text(msg)
    assert session_log.find_session_by_message_id(101) == (new if target_id == 42 else active)
    assert session_log.find_session_by_message_id(99) is None
    assert {entry["text"] for entry in diary.entries()} == {"Старый ответ", "Новая запись"}


def test_purge_scopes_history_and_delivery_slots(diary_root, monkeypatch):
    telegram_ids.bind_legacy(1)
    question("Прежняя", 41)
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    question("Новая", 42)
    (userctx.user_root() / "_diary_delivery.json").write_text(json.dumps({
        "slots": {"old": {"message_id": 77}, "new": {"telegram_bot_id": 2, "message_id": 78}},
        "manual": {"1:10": {"telegram_bot_id": 1, "message_id": 20},
                   "2:10": {"telegram_bot_id": 2, "message_id": 79}},
    }), "utf-8")
    assert deletion_service.collect_chat_message_ids(extra_ids=[80]) == [42, 78, 79, 80]


@pytest.mark.asyncio
async def test_reply_without_current_chat_or_session_starts_a_note(diary_root, monkeypatch):
    question("Старый вопрос", 42)
    session.clear()
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    note = AsyncMock()
    monkeypatch.setattr(handlers, "_ingest_note", note)
    msg = SimpleNamespace(text="Сегодня был снег.", reply_to_message=SimpleNamespace(message_id=42))
    await handlers.on_text(msg)
    note.assert_awaited_once_with(msg, msg.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [True, False])
async def test_recovery_after_switch_keeps_text_and_drops_foreign_reply(diary_root, monkeypatch, queued):
    sid = question("Вопрос до переезда", 41)
    current = session.get()
    if queued:
        session.enqueue_answer("Ответ до переезда", message_id=42, reply_to_message_id=41)
    else:
        event = session_log.append_required(session_id=sid, role="user", kind="answer",
                                            text="Ответ до переезда", message_id=42, q_num=1)
        current.pending_answer = event["text"]
        current.pending_answer_event_id = event["event_id"]
        session.persist()
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    session._active.pop(diary_root)
    session.restore_all(only_uid=diary_root)
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == diary_root)
    service = recovery.conversation_service if queued else recovery
    monkeypatch.setattr(service, "classify_mood", AsyncMock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(service, "process_answer", AsyncMock(return_value={"reaction": "Я поняла.", "personality_delta": []}))
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))
    if queued:
        await recovery.process_queued_on_startup(bot, diary_root)
    else:
        await recovery.process_pending_on_startup(bot, diary_root)
    original, reply = session_log.session_events(sid)[1:]
    assert (original["telegram_bot_id"], original["telegram_message_id"]) == (1, 42)
    assert (reply["telegram_bot_id"], reply["telegram_message_id"], reply["reply_to_message_id"]) == (2, 42, None)
    bot.send_message.assert_awaited_once()
