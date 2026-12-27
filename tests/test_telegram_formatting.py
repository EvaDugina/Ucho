"""Контракт модели и Telegram. Отправка через сеть не нужна."""
import json

import pytest
from aiogram import Bot
from aiogram.types import ReplyParameters
from pydantic import ValidationError

from bot import formatting
from bot.groups.consent import Notice
from bot.llm_schema import GROUP_SCHEMAS, SCHEMAS
from bot.services.waiting_messages import Finding
from bot.telegram_extras import EditFolder, SendFolder, SendPrivateNotice
from bot.telegram_session import TelegramSession


def test_embedded_utf16():
    text = "🐈 лист <&_* 🐈 лист 🦉"
    marks = formatting.resolve(text, [dict(type="bold", text="лист", occurrence=2),
                                      dict(type="italic", text="🦉")], "free")
    assert marks == [dict(type="bold", offset=16, length=4), dict(type="italic", offset=21, length=2)]
    for span in [dict(type="bold", text="лист", occurrence=3), dict(type="spoiler", text=text)]:
        with pytest.raises(ValueError):
            formatting.resolve(text, [span], "free")


@pytest.mark.parametrize(("task", "allowed"), [
    ("lisa_dialogue", ["spoiler"]), ("lisa_entry", ["bold", "italic", "underline", "strikethrough", "spoiler"]),
    ("sunday", ["spoiler"]), ("return", ["spoiler"]), ("lisa_war", []), ("lisa_poem", []),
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
    for spans in [[dict(spoiler, text="нежность")], [spoiler, dict(type="italic", text="Я")],
                  [spoiler, spoiler], [dict(spoiler, text="солгала.")]]:
        with pytest.raises(ValidationError):
            schema.validate_python(dict(answer, spans=spans))


def test_ephemeral_form_and_folder():
    session = TelegramSession()
    bot = Bot("1:offline", session=session)
    item = Notice("invite", "epoch", 123, 99, 11, 432, 0, 888, "Только в памяти")
    notice = SendPrivateNotice(chat_id=-55, message_thread_id=item.thread, **item.content(),
                               ephemeral_message_parameters={"receiver_user_id": item.uid},
                               reply_parameters=ReplyParameters(message_id=item.mid))

    def fields(method):
        form = session.build_form_data(bot, method)
        return {field["name"]: value for field, _, value in form._fields}

    data = fields(notice)
    assert json.loads(data["ephemeral_message_parameters"]) == {"receiver_user_id": 123}
    assert data["message_thread_id"] == "432" and json.loads(data["reply_parameters"])["message_id"] == 99
    assert "notice:" in data["reply_markup"] and item.text not in str(data)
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
