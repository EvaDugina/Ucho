from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import FSInputFile, Update

from bot import commands, handlers, userctx, users, vault
from bot.config import OWNER_TELEGRAM_ID
from bot.errors import LLMError
from bot.services import start_caption, start_mirror


def test_exact_command_list_and_removed_handlers_absent():
    assert [item.command for item in commands.BOT_COMMANDS] == [
        "liza",
        "telo",
        "poem",
        "mylouvre",
        "pebble",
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
    assert callback_names.index("unknown_command") > callback_names.index("cmd_leta")


def test_start_drawings_keep_layout_and_shared_counter():
    details = {
        1: "    ( o o)   р   (o o )",
        2: r"   (\_/)     р     (\_/)",
        3: "  ╚═══ஓ๑♡๑ஓ═══ஓ๑♡๑ஓ═══╝",
        5: "            о к а х ░\n                а х",
        8: "   [██████████████░░] 87%",
        11: "  ( . .)     з       (. . )",
    }
    assert start_caption.CAPTIONS.keys() == details.keys()
    assert len(set(start_caption.CAPTIONS.values())) == 6
    for number, text in start_caption.CAPTIONS.items():
        assert details[number] in text
        assert "  ▄███  █   █  ▀███▄   ▄█▄\n" in text and "в   я б л о к а х" in text
        assert "\n  Ты пишешь мне,\n  а в моём саду\n" in text
        assert "\n         ещё   одна\n      с т р а н и ц а\n       моего дневника.\n\n" in text
        assert text.endswith("\n\n  вы здесь     [000001]\n  я здесь      [000001]")
        assert text.count("[00000") == 2
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        assert max(map(len, text.splitlines())) <= 30


@pytest.fixture
def greeting(as_user):
    start_mirror._files.cache_clear()
    sticker = SimpleNamespace(file_id="original", file_unique_id=start_mirror.MIRROR_ID)
    uploaded = SimpleNamespace(sticker=SimpleNamespace(file_id="local"))
    bot = SimpleNamespace(
        id=1, set_my_commands=AsyncMock(), send_sticker=AsyncMock(return_value=uploaded),
        get_sticker_set=AsyncMock(return_value=SimpleNamespace(stickers=[sticker])),
    )
    return SimpleNamespace(bot=bot, chat=SimpleNamespace(id=as_user), answer=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["missing", "network", "rejected"])
async def test_start_registers_commands_and_reuses_uploaded_mirror(greeting, unavailable):
    message = greeting
    bot = message.bot
    if unavailable == "network":
        bot.get_sticker_set.side_effect = TimeoutError()
    elif unavailable == "missing":
        bot.get_sticker_set.return_value.stickers[0].file_unique_id = "wrong"
    else:
        bot.send_sticker.side_effect = [
            TelegramBadRequest(method=None, message="wrong file identifier"),
            bot.send_sticker.return_value, bot.send_sticker.return_value,
        ]
    await handlers.cmd_start(message)
    bot.set_my_commands.assert_awaited_once()
    sent = bot.set_my_commands.await_args.kwargs
    assert sent["scope"].chat_id == OWNER_TELEGRAM_ID
    assert sent["commands"] == commands.BOT_COMMANDS
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] in start_caption.CAPTIONS.values()
    stickers = [call.args[1] for call in bot.send_sticker.await_args_list]
    if unavailable == "rejected":
        assert stickers.pop(0) == "original"
    upload, reused = stickers
    assert isinstance(upload, FSInputFile) and reused == "local"
    data = b"".join([chunk async for chunk in upload.read(bot)])
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    assert len(data) < 512 * 1024


@pytest.mark.asyncio
async def test_start_keeps_sticker_ids_separate_for_each_bot(greeting):
    await handlers.cmd_start(greeting)
    bot = greeting.bot
    bot.id = 2
    bot.get_sticker_set.return_value.stickers[0].file_id = "second"
    await handlers.cmd_start(greeting)
    assert [c.args[1] for c in bot.send_sticker.await_args_list] == [
        "original", "original", "second", "second",
    ]


@pytest.mark.asyncio
async def test_start_recovers_original_and_replaces_only_rejected_last_sticker(greeting, monkeypatch):
    monkeypatch.setattr(start_caption, "choice", min)
    bot = greeting.bot
    pack = bot.get_sticker_set.return_value
    bot.get_sticker_set.side_effect = [TimeoutError(), pack]
    await handlers.cmd_start(greeting)
    bot.send_sticker.reset_mock()
    bot.send_sticker.side_effect = [None, TelegramBadRequest(method=None, message="invalid sticker"), None]
    await handlers.cmd_start(greeting)
    assert [c.args[1] for c in bot.send_sticker.await_args_list] == ["original", "original", "local"]
    assert [c.args[0] for c in greeting.answer.await_args_list] == [
        start_caption.CAPTIONS[1], start_caption.CAPTIONS[2],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["first", "last", "copy"])
async def test_start_does_not_duplicate_on_uncertain_delivery(greeting, monkeypatch, failure):
    monkeypatch.setattr(start_caption, "choice", min)
    bot = greeting.bot
    if failure == "copy":
        bot.get_sticker_set.side_effect = TimeoutError()
    bot.send_sticker.side_effect = [None, TimeoutError()] if failure == "last" else [TimeoutError()]
    await handlers.cmd_start(greeting)
    assert bot.send_sticker.await_count == (2 if failure == "last" else 1)
    greeting.answer.assert_awaited_once()
    assert start_caption.choose(bot.id)[0] == 2


def test_help_matches_telegram_menu():
    message = SimpleNamespace(answer=AsyncMock())
    asyncio.run(handlers.cmd_help(message))
    assert "https://open-meteo.com/" in message.answer.await_args.args[0]
    assert set(re.findall(r"^/([a-z]+) ", message.answer.await_args.args[0], re.M)) == {
        item.command for item in commands.STUDIO_COMMANDS
    }


@pytest.fixture(scope="module")
def dispatcher():
    dp = handlers.router.parent_router
    if dp is None:
        dp = Dispatcher()
        dp.include_router(handlers.router)
    return dp


@pytest.mark.asyncio
async def test_pebble_sends_only_text(dispatcher, monkeypatch):
    owner = OWNER_TELEGRAM_ID
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == owner)
    sender = {"id": owner, "first_name": "Автор", "is_bot": False}
    update = Update.model_validate({"update_id": 1, "message": {
        "message_id": 2, "date": 10, "chat": {"id": owner, "type": "private"},
        "from": sender, "text": "/pebble",
    }})

    request = AsyncMock()
    await dispatcher.feed_update(Bot("1:test", session=request), update)
    request.assert_awaited_once()
    reply = request.await_args.args[1]
    assert isinstance(reply, SendMessage) and reply.text == "Больно."
    assert reply.chat_id == owner


@pytest.mark.asyncio
async def test_telo_only_sends_miniatures_to_private_owner(dispatcher, as_user, monkeypatch):
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    example = "Белый налив."
    generate = AsyncMock(side_effect=[example, LLMError("generation failed")])
    monkeypatch.setattr(handlers.diary_delivery, "margin", generate)
    request = AsyncMock(return_value=SimpleNamespace(message_id=50))
    bot = Bot("1:test", session=request)

    async def command(uid, chat_type, chat_id, message_id):
        update = Update.model_validate({"update_id": message_id, "message": {
            "message_id": message_id, "date": 10, "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": uid, "first_name": "Автор", "is_bot": False}, "text": "/telo",
        }})
        await dispatcher.feed_update(bot, update)

    await command(as_user + 1, "private", as_user + 1, 1)
    await command(as_user, "group", -10, 2)
    generate.assert_not_awaited()
    request.assert_not_awaited()

    await command(as_user, "private", as_user, 3)
    generate.assert_awaited_once_with([])
    assert request.await_count == 3  # временная реплика, удаление, ответ
    reply = request.await_args.args[1]
    assert isinstance(reply, SendMessage) and reply.text == example and reply.chat_id == as_user
    path = userctx.user_root() / "_diary_delivery.json"
    before = path.read_bytes()
    await command(as_user, "private", as_user, 4)
    generate.assert_awaited_with([example])
    assert request.await_args.args[1].text == LLMError("generation failed").user_message
    assert path.read_bytes() == before
    assert list(vault.sessions_dir().iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "expected"), [
    ({"text": "/miniature"}, "Не знаю такой команды."),
    *[({"text": "/" + name + " текст"}, "Не знаю такой команды.") for name in ("ucho", "upload", "sea")],
    ({"document": {"file_id": "f", "file_unique_id": "u"}}, "Я принимаю только текст."),
    ({"document": {"file_id": "f", "file_unique_id": "u"}, "caption": "/upload"}, "Я принимаю только текст."),
    ({"document": {"file_id": "f", "file_unique_id": "u"}, "caption": "/ask"}, "Я принимаю только текст."),
    ({"data": "sea:b:old"}, "Действие недоступно"),
])
async def test_retired_inputs_only_reply(dispatcher, as_user, monkeypatch, content, expected):
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    sender = {"id": as_user, "first_name": "Автор", "is_bot": False}
    message = {"message_id": 1, "date": 10, "chat": {"type": "private", "id": as_user}, "from": sender}
    if "data" in content:
        update = {"callback_query": {"id": "q", "from": sender, "message": message, "chat_instance": "c", **content}}
    else:
        update = {"message": {**message, **content}}
    request = AsyncMock()
    bot = Bot("1:test", session=request)
    await dispatcher.feed_update(bot, Update.model_validate({"update_id": 1, **update}))
    request.assert_awaited_once()
    assert request.await_args.args[1].text.startswith(expected)
    assert list(vault.sessions_dir().iterdir()) == []
    assert not vault.state_file().exists()


@pytest.mark.asyncio
async def test_topic_button_still_routes_to_manual_question(dispatcher, as_user, monkeypatch):
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    generate = AsyncMock()
    monkeypatch.setattr(handlers, "_generate_question", generate)
    sender = {"id": as_user, "first_name": "Автор", "is_bot": False}
    update = Update.model_validate({"update_id": 2, "callback_query": {
        "id": "q", "chat_instance": "c", "from": sender, "data": "ask:work",
        "message": {"message_id": 2, "date": 10, "chat": {"type": "private", "id": as_user}},
    }})
    bot = Bot("1:test", session=AsyncMock())
    await dispatcher.feed_update(bot, update)
    generate.assert_awaited_once_with(bot, as_user, domain="work")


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
    callback = SimpleNamespace(
        data="ask:work",
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=as_user),
        message=SimpleNamespace(chat=SimpleNamespace(id=as_user), message_id=42),
        bot=SimpleNamespace(delete_message=delete_message, send_message=AsyncMock()),
    )

    asyncio.run(handlers.cb_ask_domain(callback))

    assert order == ["question", "delete"]
    callback.answer.assert_awaited_once()


def test_ask_button_keeps_topic_menu_when_question_fails(as_user, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise LLMError("offline")

    monkeypatch.setattr(handlers, "_generate_question", fail)
    delete_message = AsyncMock()
    callback = SimpleNamespace(
        data="ask:work",
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=as_user),
        message=SimpleNamespace(chat=SimpleNamespace(id=as_user), message_id=42),
        bot=SimpleNamespace(delete_message=delete_message, send_message=AsyncMock()),
    )

    asyncio.run(handlers.cb_ask_domain(callback))

    delete_message.assert_not_awaited()


def test_ask_button_billing_failure_sends_chat_reply(as_user, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise LLMError("payment required", billing=True)

    monkeypatch.setattr(handlers, "_generate_question", fail)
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
