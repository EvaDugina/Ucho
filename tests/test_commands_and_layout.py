from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot import commands, handlers, userctx, vault
from bot.config import OWNER_TELEGRAM_ID
from bot.errors import LLMError


def test_exact_command_list_and_removed_handlers_absent():
    assert [item.command for item in commands.BOT_COMMANDS] == [
        "pebble",
        "ucho",
        "ask",
        "mirror",
        "leta",
        "help",
        "start",
    ]
    assert [item.command for item in commands.ADMIN_COMMANDS] == [
        "upload",
        "sea",
    ]
    for name in (
        "cmd_about",
        "cmd_adduser",
        "cmd_removeuser",
        "cmd_users",
        "cmd_echo",
        "cmd_requestion",
        "cmd_history",
        "cmd_cancel",
        "cmd_dailyall",
        "cmd_like",
        "cmd_regen",
        "cmd_remask",
        "cb_face_action",
    ):
        assert not hasattr(handlers, name)


def test_layout_contains_only_current_public_directories(as_user):
    root = userctx.user_root()
    vault.ensure_layout()
    public = sorted(path.name for path in root.iterdir() if not path.name.startswith("_"))
    assert public == ["00_raw", "01_mood", "02_personality"]
    assert (root / "00_raw" / "sessions").is_dir()
    assert (root / "01_mood" / "events").is_dir()
    assert (root / "02_personality" / "about" / "versions").is_dir()
    assert not (root / "02_personality" / "face").exists()
    assert not (root / "01_personality").exists()
    for name in ("qna", "notes", "02_concepts", "02_profile", "03_personality"):
        assert not (root / name).exists()


def test_unknown_command_handler_is_registered_after_known_handlers():
    observers = handlers.router.message.handlers
    callback_names = [item.callback.__name__ for item in observers]
    assert "unknown_command" in callback_names
    assert callback_names.index("unknown_command") > callback_names.index("cmd_sea")


def test_start_registers_commands_after_chat_becomes_available():
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    message = SimpleNamespace(
        bot=bot,
        chat=SimpleNamespace(id=1),
        from_user=SimpleNamespace(id=OWNER_TELEGRAM_ID),
        answer=AsyncMock(),
    )
    asyncio.run(handlers.cmd_start(message))
    bot.set_my_commands.assert_awaited_once()
    sent = bot.set_my_commands.await_args.kwargs
    assert sent["scope"].chat_id == 1
    assert sent["commands"][-1].command == "sea"
    message.answer.assert_awaited_once()


def test_non_owner_start_and_help_hide_book_commands():
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    message = SimpleNamespace(
        bot=bot,
        chat=SimpleNamespace(id=2),
        from_user=SimpleNamespace(id=OWNER_TELEGRAM_ID + 1),
        answer=AsyncMock(),
    )

    asyncio.run(handlers.cmd_start(message))
    assert [item.command for item in bot.set_my_commands.await_args.kwargs["commands"]] == []
    assert "/sea" not in message.answer.await_args.args[0]

    asyncio.run(handlers.cmd_help(message))
    help_text = message.answer.await_args.args[0]
    assert "/upload" not in help_text
    assert "/sea" not in help_text


def test_non_owner_cannot_upload_or_open_library(monkeypatch):
    non_owner = OWNER_TELEGRAM_ID + 1
    begin_upload_wait = Mock()
    ingest = Mock()
    list_books = Mock()
    monkeypatch.setattr(handlers.books, "begin_upload_wait", begin_upload_wait)
    monkeypatch.setattr(handlers.books, "ingest", ingest)
    monkeypatch.setattr(handlers.books, "list_books", list_books)
    bot = SimpleNamespace(download=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=non_owner),
        document=SimpleNamespace(file_name="book.txt", file_size=100),
        caption="/upload",
        bot=bot,
        answer=AsyncMock(),
    )

    asyncio.run(handlers.cmd_upload(message))
    asyncio.run(handlers.on_document(message))
    asyncio.run(handlers._handle_upload_document(message))
    asyncio.run(handlers.cmd_sea(message))

    begin_upload_wait.assert_not_called()
    ingest.assert_not_called()
    list_books.assert_not_called()
    bot.download.assert_not_awaited()
    assert message.answer.await_count == 4


def test_owner_can_open_upload_and_library(monkeypatch):
    begin_upload_wait = Mock()
    monkeypatch.setattr(handlers.books, "begin_upload_wait", begin_upload_wait)
    monkeypatch.setattr(handlers, "_sea_keyboard", lambda: ("Книги", None))
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER_TELEGRAM_ID),
        document=None,
        answer=AsyncMock(),
    )

    asyncio.run(handlers.cmd_upload(message))
    asyncio.run(handlers.cmd_sea(message))

    begin_upload_wait.assert_called_once()
    assert message.answer.await_count == 2
    assert message.answer.await_args.args[0] == "Книги"


def test_non_owner_old_sea_button_does_not_change_books(monkeypatch):
    get_book = Mock()
    monkeypatch.setattr(handlers.books, "get_book", get_book)
    callback = SimpleNamespace(
        data="sea:t:book-id:0",
        from_user=SimpleNamespace(id=OWNER_TELEGRAM_ID + 1),
        answer=AsyncMock(),
    )

    asyncio.run(handlers.cb_sea(callback))

    callback.answer.assert_awaited_once_with(
        "Библиотека доступна только владельцу.", show_alert=True
    )
    get_book.assert_not_called()


def test_owner_old_sea_button_keeps_saved_state(as_user, monkeypatch):
    monkeypatch.setattr(handlers.users, "is_owner", lambda uid: uid == as_user)
    ask = AsyncMock()
    monkeypatch.setattr(handlers, "ask_book_question", ask)
    state = {"books": {"disabled": ["old"], "scores": {"old": 3}}}
    vault._save_state(state)
    callback = SimpleNamespace(data="sea:t:old:0", from_user=SimpleNamespace(id=as_user), answer=AsyncMock())
    asyncio.run(handlers.cb_sea(callback))
    callback.answer.assert_awaited_once_with("Неизвестное действие", show_alert=True)
    ask.assert_not_awaited()
    assert vault._load_state() == state


def test_ask_button_deletes_topic_menu_after_question(as_user, monkeypatch):
    order = []

    async def generate(_bot, chat_id, *, domain):
        assert chat_id == as_user
        assert domain == "work"
        order.append("question")

    async def delete_message(*, chat_id, message_id):
        assert (chat_id, message_id) == (as_user, 42)
        order.append("delete")

    monkeypatch.setattr(handlers, "_generate_question", generate)
    monkeypatch.setattr(handlers.ratelimit, "try_acquire", lambda _uid: True)
    monkeypatch.setattr(handlers.ratelimit, "release", lambda _uid: None)
    callback = SimpleNamespace(
        data="ask:work",
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=as_user),
        message=SimpleNamespace(chat=SimpleNamespace(id=as_user), message_id=42),
        bot=SimpleNamespace(delete_message=delete_message),
    )

    asyncio.run(handlers.cb_ask_domain(callback))

    assert order == ["question", "delete"]
    callback.answer.assert_awaited_once()


def test_ask_button_keeps_topic_menu_when_question_fails(as_user, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise LLMError("offline")

    monkeypatch.setattr(handlers, "_generate_question", fail)
    monkeypatch.setattr(handlers.ratelimit, "try_acquire", lambda _uid: True)
    monkeypatch.setattr(handlers.ratelimit, "release", lambda _uid: None)
    delete_message = AsyncMock()
    callback = SimpleNamespace(
        data="ask:work",
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=as_user),
        message=SimpleNamespace(chat=SimpleNamespace(id=as_user), message_id=42),
        bot=SimpleNamespace(delete_message=delete_message),
    )

    asyncio.run(handlers.cb_ask_domain(callback))

    delete_message.assert_not_awaited()


def test_ask_button_billing_failure_sends_chat_reply(as_user, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise LLMError("payment required", billing=True)

    monkeypatch.setattr(handlers, "_generate_question", fail)
    monkeypatch.setattr(handlers.ratelimit, "try_acquire", lambda _uid: True)
    monkeypatch.setattr(handlers.ratelimit, "release", lambda _uid: None)
    send_message = AsyncMock()
    callback = SimpleNamespace(
        data="ask:work",
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=as_user),
        message=SimpleNamespace(chat=SimpleNamespace(id=as_user), message_id=42),
        bot=SimpleNamespace(send_message=send_message),
    )

    asyncio.run(handlers.cb_ask_domain(callback))

    send_message.assert_awaited_once_with(as_user, "Я без денег.")


def test_empty_library_has_no_inactive_controls(monkeypatch):
    monkeypatch.setattr(handlers.books, "list_books", lambda: [])

    text, keyboard = handlers._sea_keyboard()

    assert text == "Библиотека пока пуста. Добавь книгу через /upload."
    assert keyboard is None


def test_library_navigation_only_appears_for_multiple_pages(monkeypatch):
    library = [{"id": str(index), "title": f"Книга {index}"} for index in range(9)]
    monkeypatch.setattr(handlers.books, "list_books", lambda: library[:1])

    _, keyboard = handlers._sea_keyboard()
    assert keyboard is not None
    assert [button.text for row in keyboard.inline_keyboard for button in row] == [
        "Книга 0",
    ]

    monkeypatch.setattr(handlers.books, "list_books", lambda: library)
    _, keyboard = handlers._sea_keyboard()
    assert keyboard is not None
    assert any(button.text == "1/2" for row in keyboard.inline_keyboard for button in row)
