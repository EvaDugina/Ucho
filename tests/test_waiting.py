"""Временные блоки ожидания и отдельный, постоянный результат /waiting."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from test_groups import CHAT, OWNER, make_rig

from bot import config, lisa_mode, request_runtime, session_log, userctx
from bot.errors import VaultError
from bot.owner import waiting
from bot.owner.router import make_router
from bot.owner.ui import Panels
from bot.services import dialogue_memory, waiting_messages, wartime
from bot.telegram_extras import SendFolder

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


async def test_waiting_switch_during_generation_preserves_voice(owner, stub_completion):
    assert lisa_mode.change(True, 0)

    async def answer(task, messages, temperature):
        assert "собирательный дух матерей" in messages[0]["content"]
        assert any(hint in messages[1]["content"] for hint in wartime.HINTS.values())
        assert lisa_mode.change(False, 1)
        return FINDING

    stub_completion(answer)
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    with userctx.user_scope(OWNER):
        event = session_log.iter_events()[-1]
        assert event["role"] == "assistant" and event["metadata"]["wartime"]
    assert not lisa_mode.current()


async def test_waiting_generates_one_persistent_terminal_per_command(owner, stub_completion):
    with userctx.user_scope(OWNER):
        question = session_log.append_required(session_id="test", role="assistant", kind="question",
                                               text="Личный вопрос?", message_id=5,
                                               metadata={"mode": "question", "lisa_mask": "plain"})

    async def answer(task, messages, temperature):
        assert task == "lisa_waiting"
        # Две сессии в одну секунду сортируются по UUID, а не по номеру сообщения.
        event = max((e for e in session_log.iter_events() if e["kind"] == "waiting"),
                    key=lambda e: e["telegram_message_id"])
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
    (temporary, marks), = owner.findings
    assert marks["entities"][0].type == "pre" and temporary.message_id != sent.message_id
    assert owner.bot.session.await_args_list[-1].args[1].message_id == temporary.message_id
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
    assert model.await_count == 2 and len(owner.findings) == 1
    assert model.await_args_list[0].args[1][1] == model.await_args_list[1].args[1][1]


@pytest.mark.parametrize("form", ["spoiler", "folder", "fallback"])
async def test_waiting_chosen_form(owner, stub_completion, form):
    model = AsyncMock(return_value=dict(FINDING, form="folder" if form == "fallback" else form))
    stub_completion(model)
    methods = []

    async def send(bot, method, **kwargs):
        methods.append(method)
        if isinstance(method, SendFolder):
            if form == "fallback":
                raise TelegramBadRequest(method=method, message="Unsupported rich message")
            return SimpleNamespace(message_id=999)
        return True

    owner.bot.session.side_effect = send
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    assert [m.__api_method__ for m in methods[:2]] == ["sendChatAction", "deleteMessage"]
    assert methods[1].message_id == owner.findings[0][0].message_id
    if form == "folder":
        assert len(methods) == 3 and not owner.sent
        block, = methods[2].rich_message["blocks"]
        assert block["blocks"][0]["text"] == FINDING["filename"]
    else:
        (message, options), = owner.sent
        assert message.text.endswith(FINDING["filename"])
        assert options["entities"][-1].type == ("pre" if form == "fallback" else "spoiler")
    model.assert_awaited_once()
    with userctx.user_scope(OWNER):
        _, answer = list(session_log.iter_events())
        assert answer["metadata"]["form"] == ("terminal" if form == "fallback" else form)


async def test_typing_and_temporary_block_per_request(as_user, monkeypatch):
    bot = AsyncMock()
    bot.id = 1
    bot.send_message.side_effect = [SimpleNamespace(message_id=n) for n in (4, 5)]
    monkeypatch.setattr(waiting_messages, "next_delay", lambda: 5)
    first, second = [waiting_messages.WaitingMessage(request_runtime.Request(bot, as_user, 1, key))
                     for key in ("first", "second")]
    await first.start()
    try:
        await second.start()
        assert bot.send_chat_action.await_count == 2
        bot.send_chat_action.assert_awaited_with(chat_id=as_user, action="typing")
        assert all(c.kwargs["entities"][0].type == "pre" for c in bot.send_message.await_args_list)
        bot.delete_message.assert_not_awaited()
        await first.stop()
        bot.delete_message.assert_awaited_once_with(chat_id=as_user, message_id=4)
        saved, = request_runtime.bot_state(request_runtime.load_state(), bot.id)["waiting"]
        assert saved == {"request_id": "second", "chat_id": as_user, "message_id": 5}
        assert not second.task.done() and not second.typing_task.done()
        finding = waiting_messages.Finding("system", "Путь\nОткрыть 👁 архив")
        await second._edit(5, finding)
        edit = bot.edit_message_text.await_args.kwargs
        assert edit["message_id"] == 5 and edit["entities"][0].type == "pre"
        assert edit["text"] == finding.terminal_text()
    finally:
        await first.stop()
        await second.stop()
    assert all(w.task.done() and w.typing_task.done() for w in (first, second))
    assert bot.delete_message.await_count == 2
    bot.delete_message.assert_awaited_with(chat_id=as_user, message_id=5)
    assert request_runtime.bot_state(request_runtime.load_state(), bot.id)["waiting"] is None


async def test_cancel_during_first_send_deletes_late_id(as_user):
    started, release = asyncio.Event(), asyncio.Event()
    bot = AsyncMock()
    bot.id = 1

    async def send(*args, **kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(message_id=61)

    async def run():
        async with waiting_messages.while_writing(bot, as_user):
            pytest.fail("После отмены генерация не должна запускаться")

    bot.send_message.side_effect = send
    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    bot.delete_message.assert_awaited_once_with(chat_id=as_user, message_id=61)
    assert request_runtime.bot_state(request_runtime.load_state(), bot.id)["waiting"] is None


async def test_uncertain_folder_reuses_ready_result_after_restart(owner, monkeypatch):
    answer = waiting_messages.Finding("files", "Путь\nмоя_тайна.txt", "folder")
    model = AsyncMock(return_value=answer)
    monkeypatch.setattr(waiting_messages, "generate_finding", model)
    calls = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendFolder):
            calls.append(method.rich_message)
            if len(calls) == 1:
                raise TimeoutError()
            return SimpleNamespace(message_id=899)
        return True

    owner.bot.session.side_effect = transport
    actor = SimpleNamespace(chief=True, can=lambda cmd: True, service=None,
                            ui=Panels(owner.bot, owner.store, OWNER))
    with userctx.user_scope(OWNER):
        with pytest.raises(TimeoutError):
            await waiting.accept(actor, SimpleNamespace(message_id=779, text="/waiting", from_user=None))
        (path, old), = waiting.pending_items(owner.bot.id, OWNER)
        assert old["ready"] == {"form": "folder", "text": answer.text, "wartime": False}
        assert len(calls) == 1 and not owner.sent
        assert lisa_mode.change(True, 0)
        await waiting.review(actor)
        assert len(calls) == 1 and "Продолжить" in str(owner.sent[-1][0].reply_markup)
        await waiting.review(actor)
        reminders = {msg.message_id for msg, _ in owner.sent}
        owner.bot.edit_message_reply_markup = AsyncMock()
        await waiting.choose(actor, path, old, True)
        await waiting.choose(actor, path, old, True)
        assert len(reminders) == 2
        assert {c.kwargs["message_id"] for c in owner.bot.edit_message_reply_markup.await_args_list} == reminders
        assert calls == [answer.rich(), answer.rich()]
        assert not path.exists()
        model.assert_awaited_once()
        assert len(owner.findings) == 1  # Досылка готового результата обходится без генерации.
        _, saved = list(session_log.iter_events())
        assert saved["text"] == answer.text and saved["telegram_message_id"] == 899
        assert not saved["metadata"]["wartime"]


async def test_waiting_does_not_send_prompt_or_draft_on_failure(owner, stub_completion):
    model = AsyncMock(return_value={"text": "внутренний ответ"})
    stub_completion(model)
    await owner.text("/waiting", uid=OWNER, chat=OWNER)
    assert model.await_count == 2
    (sent, _), = owner.sent
    assert "дважды" in sent.text and "внутренний" not in sent.text and "/admin" not in sent.text
