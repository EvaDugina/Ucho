"""Команда владельца изолирована от переписки и смены обычных находок."""
import json
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from test_groups import CHAT, OWNER, make_rig

from bot import config, session_log, userctx
from bot.errors import VaultError
from bot.owner.router import make_router
from bot.services import dialogue_memory, waiting_messages

pytestmark = pytest.mark.asyncio
FINDING = {"folders": ["ЕМУ", "черновик"], "filename": "ко_мне_вписать_карандашом.txt"}


@pytest.fixture
def owner(tmp_path, monkeypatch):
    rig = make_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(config, "GROUP_KEYS_PATH", tmp_path / "keys")
    rig.dp = Dispatcher()
    rig.dp.include_router(make_router(rig.bot, None))
    return rig


async def test_waiting_owner_only_and_no_arguments(owner, stub_completion):
    model = AsyncMock()
    stub_completion(model)
    for uid, chat in ((3, 3), (3, OWNER), (OWNER, 3), (OWNER, CHAT)):
        await owner.text("/waiting", uid=uid, chat=chat)
    assert not owner.sent
    await owner.text("/waiting текст", uid=OWNER, chat=OWNER)
    assert owner.sent[-1][0].text == "Пришли мне /waiting отдельно, без приписки. Я за неё сразу и ухвачусь."
    model.assert_not_awaited()


async def test_waiting_requires_raw_before_generation(owner, stub_completion, monkeypatch):
    def fail(**kwargs):
        raise VaultError("ошибка записи raw")

    monkeypatch.setattr(session_log, "append_required", fail)
    model = AsyncMock(return_value=FINDING)
    stub_completion(model)
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    model.assert_not_awaited()
    assert owner.sent[-1][0].text == "Я перерыла весь секретер. Нашла ключ от него же. Загляни попозже."


async def test_waiting_generates_one_persistent_terminal_per_command(owner, stub_completion):
    with userctx.user_scope(OWNER):
        question = session_log.append_required(session_id="test", role="assistant", kind="question",
                                               text="Личный вопрос?", message_id=5,
                                               metadata={"mode": "question", "lisa_mask": "plain"})
    deck = dict(waiting_messages._decks)

    async def answer(task, messages, temperature):
        assert task == "lisa_waiting"
        # Две сессии в одну секунду сортируются по UUID, а не по номеру сообщения.
        event, = [e for e in session_log.iter_events() if e["telegram_message_id"] == owner.n]
        assert event["kind"] == "waiting" and event["text"] == "/waiting"
        assert "каждый_день_заменить_на_иногда.txt" in messages[0]["content"]
        assert "Личный вопрос" not in str(messages)
        assert set(json.loads(messages[1]["content"])) == {"mood"}
        return FINDING

    model = AsyncMock(side_effect=answer)
    stub_completion(model)
    command = await owner.text("/waiting", uid=OWNER, chat=OWNER)
    await owner.feed({"message": command})
    model.assert_awaited_once()
    (sent, options), = owner.sent
    assert sent.chat.id == OWNER
    assert sent.text == "C:\\ЛИЗА\\ЕМУ\\черновик\\\n> ко_мне_вписать_карандашом.txt"
    block, = options["entities"]
    assert (block.type, block.offset, block.length) == ("pre", 0, len(sent.text))
    assert not sent.reply_markup and options["parse_mode"] is None
    assert waiting_messages._decks == deck
    with userctx.user_scope(OWNER):
        events = [e for e in session_log.iter_events() if e["kind"] == "waiting"]
        assert [e["telegram_message_id"] for e in events] == [command.message_id, sent.message_id]
        assert dialogue_memory.question_for(question["telegram_bot_id"]) == question
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    assert model.await_count == len(owner.sent) == 2


@pytest.mark.parametrize("invalid", [
    {"folders": ["верх\\низ"], "filename": "ответ.txt"},
    {"folders": ["ЛИЧНОЕ"], "filename": "а.txt\n> ещё.txt"},
    {"folders": [], "filename": "ответ.txt"},
    {"folders": ["ЛИЧНОЕ"], "filename": "ответ.bmp"},
    {"folders": ["ЛИЧНОЕ"], "filename": "а" * 37 + ".txt"},
])
async def test_waiting_retries_format_once(owner, stub_completion, invalid):
    model = AsyncMock(side_effect=[invalid, FINDING])
    stub_completion(model)
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    assert len(owner.sent) == 1 and owner.sent[0][0].text.endswith(FINDING["filename"])
    assert model.await_count == 2
    assert model.await_args_list[0].args[1][1] == model.await_args_list[1].args[1][1]


async def test_waiting_does_not_send_prompt_or_draft_on_failure(owner, stub_completion):
    model = AsyncMock(return_value={"text": "внутренний ответ"})
    stub_completion(model)
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    assert model.await_count == 2
    (sent, _), = owner.sent
    assert "дважды" in sent.text and "внутренний" not in sent.text and "/admin" not in sent.text
