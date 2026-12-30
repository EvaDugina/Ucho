"""Контракт модели и Telegram. Отправка через сеть не нужна."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ReplyParameters
from pydantic import ValidationError
from test_apples import CHOSEN
from test_apples import tg as tg_fixture

from bot import formatting, session_log
from bot.groups import consent
from bot.llm_schema import GROUP_SCHEMAS, SCHEMAS
from bot.services import private_delivery, reply_quote
from bot.services.waiting_messages import Finding
from bot.telegram_extras import EditFolder, PrivateReminder, SendFolder, SendPrivateNotice
from bot.telegram_session import TelegramSession

tg = tg_fixture


@pytest.mark.asyncio
async def test_quote_current_message_only_on_first_part(tg, stub_completion):
    answer = {"text": "Ветер. " * 610, "mood": "тихо", "quote": {"text": "сад", "occurrence": 2}}
    stub_completion(AsyncMock(side_effect=[CHOSEN, answer]))
    await tg.feed({"text": "  🍏 сад сад!", "message_id": 83, "entities": [
        dict(type="bold", offset=5, length=7), dict(type="italic", offset=9, length=3),
    ]})
    first, last = tg.calls[-2:]
    params = first.reply_parameters
    assert params.message_id == 83 and params.quote == "сад" and params.quote_position == 9
    form = TelegramSession().build_form_data(tg.bot, first)
    fields = {field["name"]: value for field, _, value in form._fields}
    wire = json.loads(fields["reply_parameters"])
    assert wire["quote_position"] == 9 and wire["quote"] == "сад" and "quote_parse_mode" not in wire
    assert wire["quote_entities"] == [dict(type=k, offset=0, length=3) for k in ("bold", "italic")]
    assert [(e.type, e.offset, e.length) for e in params.quote_entities] == [("bold", 0, 3), ("italic", 0, 3)]
    assert last.reply_parameters is None
    letter = private_delivery.current(tg.bot.id)
    assert letter["metadata"]["reply_quote"]["quote_position"] == 9
    saved = session_log.iter_events()[-1]
    assert saved["text"] == answer["text"]
    assert saved["metadata"]["reply_quote"] == letter["metadata"]["reply_quote"]


def test_quote_journal_boundaries():
    quote = {"quote": "🍎", "quote_position": 0}
    meta = {"mode": "reaction", "reply_quote": quote}
    letter = {"metadata": meta, "reply": 73}
    formatting.validate_delivery(letter)
    for bad in (dict(letter, reply=None), dict(letter, metadata=dict(meta, mode="question")),
                dict(letter, metadata=dict(meta, entities=[]))):
        with pytest.raises(ValueError):
            formatting.validate_delivery(bad)
    for changes in ({"quote": ""}, {"quote_position": -1}, {"message_id": 7},
                    {"quote_entities": [{"type": "bold", "offset": 1, "length": 1}]}):
        with pytest.raises(ValueError):
            formatting.validate_delivery(dict(letter, metadata=dict(meta, reply_quote=quote | changes)))


def test_quote_policy_and_unusable_fragments():
    reply = {"text": "Скажи ещё раз.", "mood": "тихо", "quote": {"text": "мы"}}
    for table in (SCHEMAS, GROUP_SCHEMAS):
        assert table["lisa_dialogue"].validate_python(reply).quote.text == "мы"
    for kind in ("plain", "sunday", "return", "lisa_entry", "lisa_question", "lisa_war", "lisa_poem"):
        with pytest.raises(ValidationError):
            GROUP_SCHEMAS[kind].validate_python(dict(reply, text="Скажешь?"))
    assert reply_quote.select(reply["quote"], "Только я") is None
    assert reply_quote.select({"text": "я" * 1025}, "я" * 1025) is None
    assert reply_quote.select(reply["quote"], "мы", {"normalized": True}) is None
    for kind in ("lisa_dialogue", "plain", "return"):
        with pytest.raises(ValidationError):
            GROUP_SCHEMAS[kind].validate_python(dict(text="Первая.\n \nВторая.", mood="тихо"))
    assert GROUP_SCHEMAS["lisa_poem"].validate_python(dict(text="Я\n\nты", mood="тихо")).text == "Я\n\nты"


@pytest.mark.asyncio
async def test_rejected_quote_recorded_as_plain(tg, stub_completion):
    answer = {"text": "Побудь.", "mood": "тихо", "quote": {"text": "ещё"}}
    stub_completion(AsyncMock(side_effect=[CHOSEN, answer]))

    async def reject_quote(bot, method, **kwargs):
        if (params := getattr(method, "reply_parameters", None)) and params.quote:
            assert private_delivery.current(tg.bot.id)["metadata"]["reply_quote"]["quote"] == "ещё"
            raise TelegramBadRequest(method=method, message="Bad Request: QUOTE_TEXT_INVALID")
        return await tg.transport(bot, method, **kwargs)

    tg.bot.session.side_effect = reject_quote
    await tg.feed({"text": "Мне ещё побыть?", "message_id": 83})
    assert tg.calls[-1].reply_parameters.message_id == 83 and tg.calls[-1].reply_parameters.quote is None
    assert "reply_quote" not in private_delivery.current(tg.bot.id)["metadata"]
    assert "reply_quote" not in session_log.iter_events()[-1]["metadata"]


@pytest.mark.asyncio
async def test_quote_refused_keeps_parent_and_never_retries_on_timeout():
    bot = SimpleNamespace(send_message=AsyncMock())
    options = dict(parent=7, quote={"quote": "рядом", "quote_position": 0}, message_thread_id=55)
    bot.send_message.side_effect = [TelegramBadRequest(method=None, message="Bad Request: QUOTE_TEXT_INVALID"), 1]
    assert await reply_quote.send(bot, -11, "Побудь.", **options) == 1
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["reply_parameters"].message_id == 7 and kwargs["reply_parameters"].quote is None
    assert kwargs["message_thread_id"] == 55
    for error in (TimeoutError(), TelegramBadRequest(method=None, message="message to be replied not found")):
        bot.send_message.reset_mock()
        bot.send_message.side_effect = error
        with pytest.raises(type(error)):
            await reply_quote.send(bot, -11, "Побудь.", **options)
        bot.send_message.assert_awaited_once()


def test_embedded_utf16():
    text = "🐈 лист <&_* 🐈 лист 🦉"
    marks = formatting.resolve(text, [dict(type="spoiler", text="лист", occurrence=2),
                                      dict(type="spoiler", text="🦉")], "free")
    assert marks == [dict(type="spoiler", offset=16, length=4), dict(type="spoiler", offset=21, length=2)]
    for span in [dict(type="spoiler", text="лист", occurrence=3), dict(type="spoiler", text=text)]:
        with pytest.raises(ValueError):
            formatting.resolve(text, [span], "free")


@pytest.mark.parametrize(("task", "allowed"), [
    ("lisa_dialogue", []), ("lisa_entry", ["spoiler"]), ("plain", []),
    ("sunday", []), ("return", []), ("lisa_war", []), ("lisa_poem", []),
])
def test_form_policy(task, allowed):
    for kind in ("bold", "italic", "underline", "strikethrough", "spoiler"):
        data = dict(text="Мой секрет.", mood="тихо", spans=[dict(type=kind, text="секрет")])
        if kind in allowed:
            assert GROUP_SCHEMAS[task].validate_python(data).text == data["text"]
        else:
            with pytest.raises(ValidationError):
                GROUP_SCHEMAS[task].validate_python(data)


def test_open_question_and_single_family():
    answer = dict(text="Я солгала. Откуда такая нежность?", mood="тихо")
    spoiler = dict(type="spoiler", text="солгала")
    schema = SCHEMAS["lisa_question"]
    schema.validate_python(dict(answer, spans=[spoiler]))
    for kind in ("bold", "italic", "underline", "strikethrough"):
        with pytest.raises(ValidationError):
            schema.validate_python(dict(answer, spans=[dict(spoiler, type=kind)]))
    for spans in [[dict(spoiler, text="нежность")], [spoiler, dict(type="italic", text="Я")],
                  [spoiler, spoiler], [dict(spoiler, text="солгала.")]]:
        with pytest.raises(ValidationError):
            schema.validate_python(dict(answer, spans=spans))


def test_ephemeral_form_and_folder():
    session = TelegramSession()
    bot = Bot("1:offline", session=session)
    target = "https://t.me/lisa_test_bot?start=g_ask_invite_token"
    params = dict(chat_id=-55, message_thread_id=432, ephemeral_message_parameters={"receiver_user_id": 123},
                  reply_parameters=ReplyParameters(message_id=99))
    notice = SendPrivateNotice(**params, **consent.card(target, "nonce"))

    def fields(method):
        form = session.build_form_data(bot, method)
        return {field["name"]: value for field, _, value in form._fields}

    data = fields(notice)
    assert notice.__api_method__ == "sendPhoto" and data["has_spoiler"] == "true"
    assert data["photo"].startswith("attach://") and notice.photo.path.name == "start-mirror.jpg"
    assert notice.photo.path.is_file() and 0 < len(data["caption"]) <= 1024
    assert data["caption"] == consent.ASK and "text" not in data
    (row,) = json.loads(data["reply_markup"])["inline_keyboard"]
    assert row == [{"text": "Разрешить", "callback_data": "notice:nonce:accept"}]
    entity, = json.loads(data["caption_entities"])
    assert entity["type"] == "text_link" and entity["url"] == target
    assert data["caption"][entity["offset"]:entity["offset"] + entity["length"]] == "увидеть и помнить"
    assert json.loads(data["ephemeral_message_parameters"]) == {"receiver_user_id": 123}
    assert data["message_thread_id"] == "432" and json.loads(data["reply_parameters"])["message_id"] == 99
    reminder = PrivateReminder(**params, text=consent.REMINDER,
                               entities=[consent.link(consent.REMINDER, "видеть и помнить", target)])
    data = fields(reminder)
    assert "reply_markup" not in data and json.loads(data["link_preview_options"])["is_disabled"]
    assert json.loads(data["entities"])[0]["url"] == target
    assert json.loads(data["ephemeral_message_parameters"]) == {"receiver_user_id": 123}
    with pytest.raises(ValueError):
        fields(notice.model_copy(update={"ephemeral_message_parameters": {}}))
    msg = dict(message_id=0, ephemeral_message_id=222, date=12, chat=dict(type="supergroup", id=-55),
               receiver_user=dict(id=123, first_name="Ваня", is_bot=False))
    response = session.check_response(bot, notice, 200, json.dumps({"ok": True, "result": msg}))
    assert response.result.ephemeral_message_id == 222
    rich = Finding("files", "Письма\nтебе.txt", "folder").rich()
    for method in (SendFolder(chat_id=123, rich_message=rich),
                   EditFolder(chat_id=123, message_id=12, rich_message=rich)):
        data = fields(method)
        assert "text" not in data
        block, = json.loads(data["rich_message"])["blocks"]
        assert block["type"] == "details" and block["summary"] == "Письма"
        assert block["blocks"] == [{"type": "paragraph", "text": "тебе.txt"}]
