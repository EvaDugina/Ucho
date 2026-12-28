"""Контракт ожидания и замены запросов на настоящем маршрутизаторе без сети."""
from __future__ import annotations

import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import DeleteMessage, EditMessageText, SendChatAction, SendMessage
from aiogram.types import Message, Update

from bot import (
    config,
    handlers,
    llm,
    recovery,
    request_runtime,
    session,
    session_log,
    userctx,
    users,
)
from bot.services import (
    conversation_service,
    telegram_books,
    telegram_voices,
    voice_service,
    waiting_messages,
)


@pytest_asyncio.fixture
async def rig(as_user, monkeypatch):
    await request_runtime.shutdown()
    monkeypatch.setattr(users, "is_allowed", lambda uid: uid == as_user)
    monkeypatch.setattr(waiting_messages, "next_delay", lambda: 0.005)
    calls = []
    ids = itertools.count(10000)

    async def transport(bot, method, **kwargs):
        calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message.model_validate({
                "message_id": next(ids), "date": 10,
                "chat": {"id": as_user, "type": "private"}, "text": method.text,
            }).as_(bot)
        return True

    bot = Bot("1:offline", session=AsyncMock(side_effect=transport))
    dp = handlers.router.parent_router
    if dp is None:
        dp = Dispatcher()
        dp.include_router(handlers.router)

    async def feed(text, number=1, *, sender=as_user, group=False):
        update = Update.model_validate({"update_id": number, "message": {
            "message_id": number, "date": 10,
            "chat": {"id": -10, "type": "group"} if group else {"id": sender, "type": "private"},
            "from": {"id": sender, "first_name": "Владелец", "is_bot": False},
            **({"text": text} if isinstance(text, str) else text),
        }})
        await dp.feed_update(bot, update)

    monkeypatch.setattr(conversation_service, "classify_mood", AsyncMock(return_value={
        "sign": "-", "energy": "high", "direction": "auto", "quality": "тревога", "dominance": "low",
    }))
    async def tap(data, mid, number, sender=as_user):
        await dp.feed_update(bot, Update.model_validate({"update_id": number, "callback_query": {
            "id": str(number), "chat_instance": "local", "data": data,
            "from": {"id": sender, "first_name": "Читатель", "is_bot": False},
            "message": {"message_id": mid, "date": 10, "text": "Кнопки",
                        "chat": {"id": as_user, "type": "private"}},
        }}))

    yield SimpleNamespace(bot=bot, dp=dp, feed=feed, calls=calls, uid=as_user, tap=tap)
    await request_runtime.shutdown()


@pytest.mark.asyncio
async def test_dialogue_index_rebuild_after_failure_and_correction(as_user, stub_completion):
    from bot import telegram_ids
    from bot.services import apples, dialogue_memory

    bot_id = telegram_ids.current_bot_id()
    edition = apples.baseline()
    fact = {"kind": "fact", "turn": 0, "topic": "имя", "detail": "Саша", "keywords": ["зовут"]}
    joke = {"kind": "episode", "turn": 1, "topic": "наша шутка", "detail": "кот в короне",
            "keywords": ["король", "королевский"]}
    correction = {**fact, "detail": "Александра"}
    responses = [{"items": [fact, joke]}, {"items": [correction]}]
    model = AsyncMock(side_effect=[{}, {}, *responses, {"items": []}, responses[0], {"items": []}])
    stub_completion(model)

    def note(n, text):
        return session_log.append_required(
            session_id=session.start().id, role="user", kind="note", message_id=n * 10,
            text=text, metadata={"dialogue": True},
        )

    def answer(event, text, partial=False):
        session_log.append_required(session_id=event["session_id"], role="assistant", kind="reaction",
                                    text=text, metadata={"dialogue": True, "partial": partial,
                                                         "answer_to": event["event_id"]})

    for n in range(1, 13):
        user = note(n, {1: "Я Саша", 2: "Кот в короне", 5: "Зови меня Александра"}.get(n, "Привет"))
        if n == 2:
            answer(user, "Заменённый ответ")
        answer(user, "Хорошо")
        if n == 2:
            answer(user, "Часть", partial=True)
        if n == 4:
            model.assert_not_awaited()
            await dialogue_memory.refresh(bot_id, edition)
            assert model.await_count == 2
            assert not (userctx.user_root() / "02_personality" / "dialogue").exists()
    for _ in range(4):
        await dialogue_memory.refresh(bot_id, edition)
    assert model.await_count == 5 and all(c.args[0] == "lisa_memory" for c in model.await_args_list)
    rows = json.loads(model.await_args_list[2].args[1][1]["content"])
    assert len(rows) == 4 and rows[1]["assistant"] == "Хорошо"
    current = note(15, "Помнишь нашего короля? Как меня зовут?")
    data = dialogue_memory.context(bot_id, current, edition)
    assert len(data["history"]) == 20 and "короне" not in str(data["history"])
    assert {i["detail"] for i in data["memories"]} == {"Александра", "кот в короне"}
    path = userctx.user_root() / "02_personality" / "dialogue" / str(bot_id)
    files = list(path.glob("*.json"))
    assert len(files) == 3
    first = next(p for p in files if "короне" in p.read_text("utf-8"))
    first.write_text("broken", encoding="utf-8")
    before = dialogue_memory._turns(bot_id, before=current["event_id"])
    await dialogue_memory.refresh(bot_id, edition, turns=before)
    assert dialogue_memory.context(bot_id, current, edition) == data
    assert len(list(path.glob("*.json"))) == 3 and model.await_count == 6
    first_event = session_log.find_event(json.loads(first.read_text())["events"][0])
    answer(first_event, "Исправленный вариант")
    assert "кот в короне" not in str(dialogue_memory.context(bot_id, current, edition)["memories"])
    before = dialogue_memory._turns(bot_id, before=current["event_id"])
    await dialogue_memory.refresh(bot_id, edition, turns=before)
    assert model.await_count == 7


def test_archive_contents():
    groups = waiting_messages.catalog()
    assert {k: len(v) for k, v in groups.items()} == {
        "common": 270, "reaction": 90, "free": 90, "weather": 90, "poem": 90,
    }
    assert len({f.text for group in groups.values() for f in group}) == 630
    for group in groups.values():
        assert {f.kind for f in group} == {"files", "system"}
        for finding in group:
            lines = finding.text.split("\n")
            assert len(lines) == 2 and all(line.strip() for line in lines)
            assert lines[0].startswith("C:\\ЛИЗА\\")
            assert lines[0].endswith("\\") and "." not in lines[0]
            assert ".bmp" not in finding.text
    catalog = {finding.text for finding in groups["common"]}
    assert "C:\\ЛИЗА\\ЛИЧНОЕ\\если спросит, скучала ли\\\nкаждый_день_заменить_на_иногда.txt" in catalog
    assert "C:\\ЛИЗА\\ДЛЯ ПУБЛИЧНОГО ЧТЕНИЯ\\\nкак_я_притворяюсь_равнодушной.pdf" in catalog
    assert "C:\\ЛИЗА\\ЛИЧНОЕ\\инструкции\\\nзачеркнуть_люблю_так_чтобы_читалось.txt" in catalog
    assert "C:\\ЛИЗА\\ПРИЛИЧИЯ\\\nПапка пуста." in catalog
    assert "C:\\ЛИЗА\\ЛИЧНОЕ\\\nне_люблю_его (38).txt" in catalog
    assert "C:\\ЛИЗА\\ГОРДОСТЬ\\\nИспользуется другой программой." in catalog
    assert "C:\\ЛИЗА\\РОСКОШЬ\\\nустать_от_ходьбы.txt" in catalog
    assert "C:\\ЛИЗА\\ПРОИСШЕСТВИЯ\\\nсела_муха.txt" in catalog
    system = {f.text for f in groups["common"] if f.kind == "system"}
    assert "C:\\ЛИЗА\\СКРОМНОСТЬ\\\nФайл не найден." in system
    assert "C:\\ЛИЗА\\ЗАВИСТЬ\\\nЗапущено 14 экземпляров." in system
    assert "C:\\ЛИЗА\\ПЛАН ПОБЕГА\\\nСначала снять туфли." in system
    assert "C:\\ЛИЗА\\МОЛЧАТЬ\\\nОшибка при запуске." in system
    assert "C:\\ЛИЗА\\ДОМ\\мама поёт\\\nОбрезать смех в конце?" in system


@pytest.mark.parametrize("mode", ["common", "reaction", "free", "weather", "poem"])
def test_phrase_deck_has_no_repeats(as_user, mode, monkeypatch):
    # Тот же ID встречается в сценариях с заданными вручную участниками.
    # Для сравнения двух полных кругов начинаем с первой находки.
    monkeypatch.setattr(waiting_messages, "_decks", {})
    monkeypatch.setattr(waiting_messages.random, "random", lambda: 0.59999)
    catalog = waiting_messages.catalog()[mode]
    first = [waiting_messages.next_finding(1, as_user, mode) for _ in catalog]
    second = [waiting_messages.next_finding(1, as_user, mode) for _ in catalog]
    assert set(first) == set(second) == set(catalog)
    assert first[-1] != second[0]


def test_shared_finds_across_commands(as_user, monkeypatch):
    monkeypatch.setattr(waiting_messages, "_decks", {})
    monkeypatch.setattr(waiting_messages.random, "random", lambda: 0.6)
    modes = itertools.cycle(["free", "weather", "reaction", "poem"])
    common = waiting_messages.catalog()["common"]
    assert {waiting_messages.next_finding(1, as_user, next(modes)) for _ in common} == set(common)


def test_waiting_draws_a_fresh_interval(monkeypatch):
    interval = (0.5, 2.5)
    bounds = iter(interval)

    def choose(low, high):
        assert (low, high) == interval
        return next(bounds)

    monkeypatch.setattr(waiting_messages.random, "uniform", choose)
    assert tuple(waiting_messages.next_delay() for _ in range(2)) == interval


def test_private_telegram_terminal_for_every_finding():
    for group in waiting_messages.catalog().values():
        for finding in group:
            title, caption = finding.text.split("\n")
            text, (block,) = finding.render(42)
            assert text == f"{title}\n> {caption}"
            assert (block.type, block.offset, block.length) == ("pre", 0, len(text.encode("utf-16-le")) // 2)


def test_finding_terminal_only_in_private_chat_and_unicode_offsets():
    finding = waiting_messages.Finding("system", "C:\\ЛИЗА\\САД\\🍎\\\nНет доступа.")
    text, (block,) = finding.render(42)
    assert text == "C:\\ЛИЗА\\САД\\🍎\\\n> Нет доступа."
    assert (block.type, block.offset, block.length) == ("pre", 0, 30)
    text, (code, italic) = finding.render(-100123)
    assert text == finding.text
    assert (code.type, code.offset, code.length) == ("code", 0, 15)
    assert (italic.type, italic.offset, italic.length) == ("italic", 16, 12)
    files = waiting_messages.Finding("files", "C:\\ЛИЗА\\САД\\\nяблоко.jpg")
    text, entities = files.render(-10)
    assert text == files.text
    assert [e.type for e in entities] == ["code", "code"]


@pytest.mark.parametrize("text", [
    "C:\\ЛИЗА\\САД\\", "C:\\ЛИЗА\\САД\\\n\n   ты.txt", "C:\\ЛИЗА\\САД\\\n│\nты.txt",
    "C:\\ЛИЗА\\САД\\\nя.bmp", "C:\\ЛИЗА\\САД\\\n ", "C:\\ЛИЗА\\САД\\\nты.sys",
    "C:\\ЛИЗА\\САД\nяблоко.jpg", "C:\\ЛИЗА\\САД\\яблоко.jpg\nНет доступа.",
    "C:\\ЛИЗА\\НОЧЬ\\сбежать.exe\\\nСначала снять туфли.", "C:\\ЛИЗА\\\\\nяблоко.jpg",
    "я.txt\nя (2).txt", "молчать.exe\nОшибка при запуске.", "ЛИЗА\\САД\\\nяблоко.jpg",
])
def test_invalid_finding_is_rejected(text):
    with pytest.raises(ValueError):
        waiting_messages._validate(text)


@pytest.mark.asyncio
async def test_animation_deleted_before_answer_and_absent_from_raw(rig, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def process(**kwargs):
        assert list(session_log.iter_events())[-1]["text"] == "Первая запись"
        started.set()
        await release.wait()
        return {"reaction": "Готовый ответ", "personality_delta": []}

    monkeypatch.setattr(conversation_service, "process_answer", process)
    task = asyncio.create_task(rig.feed("Первая запись"))
    await asyncio.wait_for(started.wait(), 1)
    for _ in range(100):
        if any(isinstance(m, EditMessageText) for m in rig.calls):
            break
        await asyncio.sleep(0.001)
    frames = [m for m in rig.calls if isinstance(m, (SendMessage, EditMessageText))]
    assert len(frames) >= 2 and frames[0].disable_notification
    assert all(isinstance(m, EditMessageText) and m.message_id == 10000 for m in frames[1:])
    common = {f.text for f in waiting_messages.catalog()["common"]}
    for frame in frames:
        title, caption = frame.text.split("\n")
        assert caption.startswith("> ")
        assert f"{title}\n{caption[2:]}" in common
        block, = frame.entities
        assert (block.type, block.offset, block.length) == ("pre", 0, len(frame.text.encode("utf-16-le")) // 2)
        assert frame.parse_mode is None
    assert frames[0].text != frames[1].text
    release.set()
    await asyncio.wait_for(task, 1)
    answer_at = next(i for i, m in enumerate(rig.calls) if isinstance(m, SendMessage) and m.text == "Готовый ответ")
    assert isinstance(rig.calls[answer_at - 1], DeleteMessage)
    assert [e["text"] for e in session_log.iter_events()] == ["Первая запись", "Готовый ответ"]
    assert session.get().pending_answer_event_id is None
    assert session.get().last_question == "Готовый ответ"
    assert request_runtime.bot_state(request_runtime.load_state(), 1)["waiting"] is None


@pytest.mark.asyncio
async def test_new_text_suppresses_late_result_and_keeps_both_raw(rig, monkeypatch):
    started = asyncio.Event()

    async def process(**kwargs):
        if kwargs["answer"] == "Первое":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Даже провайдер, вернувший результат после отмены, не публикует его.
                return {"reaction": "Устаревший ответ", "personality_delta": []}
        return {"reaction": "Новый ответ", "personality_delta": []}

    monkeypatch.setattr(conversation_service, "process_answer", process)
    first = asyncio.create_task(rig.feed("Первое", 1))
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(rig.feed("Второе", 2), 1)
    await first
    events = list(session_log.iter_events())
    assert sorted(e["text"] for e in events if e["role"] == "user") == ["Второе", "Первое"]
    assert [e["text"] for e in events if e["role"] == "assistant"] == ["Новый ответ"]
    assert not any(isinstance(m, SendMessage) and m.text == "Устаревший ответ" for m in rig.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/help", "/start", "/pebble", "/ask", "/leta"])
async def test_simple_command_cancels_and_prevents_recovery(rig, monkeypatch, command):
    started = asyncio.Event()

    async def process(**kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(conversation_service, "process_answer", process)
    first = asyncio.create_task(rig.feed("Запись", 1))
    await asyncio.wait_for(started.wait(), 1)
    raw = session.get().pending_answer_event_id
    await asyncio.wait_for(rig.feed(command, 2), 1)
    await first
    assert not request_runtime.can_recover(1, raw)
    assert session.get().pending_answer_event_id is None
    assert session_log.find_event(raw)["text"] == "Запись"
    assert not any(isinstance(m, SendMessage) and m.text == request_runtime.FAILURE_MESSAGE for m in rig.calls)


@pytest.mark.asyncio
async def test_location_is_rejected_even_with_previous_selection_window(rig, caplog, weather_http):
    caplog.set_level("INFO")
    point = {"latitude": 57.123456, "longitude": 38.987654}
    path = userctx.user_root() / "_louvre.json"
    path.write_text("старый файл")
    state = request_runtime.load_state()
    request_runtime.bot_state(state, 1)["latest"] = {"id": "message:1", "louvre_until": 9999999999}
    request_runtime.save_state(state)
    await rig.feed({"location": point}, sender=rig.uid + 1)
    await rig.feed({"location": point}, group=True)
    assert not rig.calls
    for n, item in enumerate([{"location": point}, {"location": {**point, "live_period": 600}},
                              {"location": point, "venue": {"location": point, "title": "Дом", "address": "Сад"}}], 2):
        await rig.feed(item, n)
        assert rig.calls[-1].text == "А напиши мне это словами. Я здесь могу только читать."
    assert path.read_text() == "старый файл" and not session_log.iter_events()
    assert all(str(value) not in caplog.text + str(request_runtime.load_state()) for value in point.values())
    weather_http.get.assert_not_called()


@pytest.mark.asyncio
async def test_management_leaves_running_private_request_alone(rig, monkeypatch, tmp_path, stub_completion):
    from bot.groups.runtime import Runtime
    from bot.groups.store import Store
    from bot.owner.router import make_router

    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", rig.uid)
    runtime = Runtime(rig.bot, store=Store(1, root=tmp_path / "data", keys=tmp_path / "keys"))
    runtime.replaying = False
    dp = Dispatcher()
    dp.include_router(make_router(rig.bot, runtime))
    stub_completion(AsyncMock(return_value={"folders": ["КОМПЛИМЕНТЫ"], "filename": "оставить_один.txt"}))
    started, release = asyncio.Event(), asyncio.Event()

    async def answer():
        started.set()
        await release.wait()

    pending = asyncio.create_task(request_runtime.run(rig.bot, rig.uid, "private", answer))
    try:
        await asyncio.wait_for(started.wait(), 1)
        state = request_runtime.load_state()
        for mid, command in enumerate(("/admin", "/send", "/waiting"), 20):
            await dp.feed_update(rig.bot, Update.model_validate({"update_id": mid, "message": {
                "message_id": mid, "date": 1, "text": command, "chat": {"id": rig.uid, "type": "private"},
                "from": {"id": rig.uid, "first_name": "Владелец", "is_bot": False},
            }}))
        assert not pending.done() and request_runtime.load_state() == state
        assert sum(isinstance(m, SendMessage) and not m.disable_notification for m in rig.calls) == 3
        assert sum(isinstance(m, SendChatAction) for m in rig.calls) == 1
        assert rig.calls[-1].text == "C:\\ЛИЗА\\КОМПЛИМЕНТЫ\\\n> оставить_один.txt"
    finally:
        release.set()
        await pending


@pytest.mark.asyncio
async def test_unknown_command_and_duplicate_do_not_cancel(rig, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def process(**kwargs):
        started.set()
        await release.wait()
        return {"reaction": "Ответ", "personality_delta": []}

    monkeypatch.setattr(conversation_service, "process_answer", process)
    await rig.feed("/mylouvre", 1)
    first = asyncio.create_task(rig.feed("Запись", 2))
    await asyncio.wait_for(started.wait(), 1)
    await rig.feed({"location": {"latitude": 53, "longitude": 43}}, 3)
    assert not (userctx.user_root() / "_louvre.json").exists()
    await rig.feed("/miniature", 4)
    await rig.feed("Запись", 2)
    assert not first.done()
    release.set()
    await first
    assert len([e for e in session_log.iter_events() if e["role"] == "user"]) == 1


@pytest.mark.asyncio
async def test_deferred_abc_keeps_raw_and_only_generates_c(rig, monkeypatch):
    process = AsyncMock(return_value={"reaction": "Ответ C", "personality_delta": []})
    monkeypatch.setattr(conversation_service, "process_answer", process)
    with request_runtime.defer():
        for number, text in enumerate(["A", "B", "C"], 1):
            await rig.feed(text, number)
        process.assert_not_awaited()
    task = request_runtime._active[(1, rig.uid)].task
    await asyncio.wait_for(task, 1)
    assert [call.kwargs["answer"] for call in process.await_args_list] == ["C"]
    assert sorted(e["text"] for e in session_log.iter_events() if e["role"] == "user") == ["A", "B", "C"]


@pytest.mark.asyncio
async def test_shutdown_preserves_pending_for_recovery(rig, monkeypatch):
    started = asyncio.Event()

    async def process(**kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(conversation_service, "process_answer", process)
    first = asyncio.create_task(rig.feed("Запись", 1))
    await asyncio.wait_for(started.wait(), 1)
    event_id = session.get().pending_answer_event_id
    await request_runtime.shutdown()
    await asyncio.gather(first, return_exceptions=True)
    assert request_runtime.can_recover(1, event_id)
    assert session.get().pending_answer_event_id == event_id


@pytest.mark.asyncio
async def test_delete_failure_keeps_each_id_and_does_not_block_answer(rig, monkeypatch):
    original = rig.bot.session.side_effect

    async def transport(bot, method, **kwargs):
        if isinstance(method, DeleteMessage):
            rig.calls.append(method)
            raise TelegramBadRequest(method=method, message="cannot delete")
        return await original(bot, method, **kwargs)

    rig.bot.session.side_effect = transport
    monkeypatch.setattr(conversation_service, "process_answer", AsyncMock(return_value={"reaction": "Ответ", "personality_delta": []}))
    await rig.feed("A", 1)
    await rig.feed("B", 2)
    sends = [m for m in rig.calls if isinstance(m, SendMessage)]
    assert [m.text for m in sends].count("Ответ") == 2
    assert len([m for m in sends if m.disable_notification]) == 2
    entries = request_runtime.bot_state(request_runtime.load_state(), 1)["waiting"]
    assert len({item["message_id"] for item in entries}) == 2
    assert {item["request_id"] for item in entries} == {"message:1", "message:2"}


@pytest.mark.asyncio
async def test_legacy_queue_only_recovers_last_raw(rig):
    session.start(domain="everyday")
    session.set_question("Вопрос", "everyday", q_num=1)
    session.enqueue_answer("A", message_id=1)
    session.enqueue_answer("B", message_id=2)
    recovery.migrate_queued()
    assert session.pending_answer_text() == "B"
    assert not session.has_queued()
    assert sorted(e["text"] for e in session_log.iter_events()) == ["A", "B"]


@pytest.mark.asyncio
async def test_retry_after_skips_frames_and_is_cancellable(as_user, monkeypatch):
    from bot.services.waiting_messages import WaitingMessage

    delays = []
    release = asyncio.Event()

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            await release.wait()

    method = EditMessageText(chat_id=as_user, message_id=1, text="Реплика")
    bot = SimpleNamespace(id=1, edit_message_text=AsyncMock(side_effect=TelegramRetryAfter(
        method=method, message="flood", retry_after=7,
    )))
    waiting = WaitingMessage(request_runtime.Request(bot, as_user, 1, "test"))
    waiting.message_id = 1
    monkeypatch.setattr(waiting_messages, "next_delay", lambda: 0.5)
    monkeypatch.setattr(waiting_messages.asyncio, "sleep", sleep)
    task = asyncio.create_task(waiting._animate())
    while len(delays) < 2:
        await asyncio.wait_for(asyncio.shield(asyncio.create_task(_turn())), 1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert delays == [0.5, 7]
    assert bot.edit_message_text.await_count == 1


async def _turn():
    event = asyncio.Event()
    asyncio.get_running_loop().call_soon(event.set)
    await event.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,target,name", [
    ("/ask work", handlers, "ask_next"),
    ("/mirror", handlers.diary_delivery.diary, "mirror"),
])
async def test_all_generation_commands_show_waiting_and_allow_cancellation(rig, monkeypatch, command, target, name):
    started = asyncio.Event()

    async def generate(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(target, name, generate)
    first = asyncio.create_task(rig.feed(command, 1))
    await asyncio.wait_for(started.wait(), 1)
    assert any(isinstance(m, SendMessage) and m.disable_notification for m in rig.calls)
    await rig.feed("/help", 2)
    await first
    assert any(isinstance(m, DeleteMessage) for m in rig.calls)
    assert rig.calls[-1].text.startswith("Для записи в дневнике")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["mood", "voice"])
async def test_cancel_during_analysis_does_not_reach_reaction(rig, monkeypatch, phase):
    started = asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    if phase == "mood":
        monkeypatch.setattr(conversation_service, "classify_mood", block)
    else:
        monkeypatch.setattr(conversation_service.voice_service, "select_mask", block)
    reaction = AsyncMock()
    monkeypatch.setattr(conversation_service, "process_answer", reaction)
    first = asyncio.create_task(rig.feed("Запись", 1))
    await asyncio.wait_for(started.wait(), 1)
    await rig.feed("/help", 2)
    await first
    reaction.assert_not_awaited()
    assert session.get().pending_voice is None


@pytest.mark.asyncio
async def test_stale_menu_does_not_cancel_generation(rig, monkeypatch):
    await rig.feed("/ask", 1)
    old_menu = request_runtime.bot_state(request_runtime.load_state(), 1)["ask_menu_id"]
    await rig.feed("/ask", 2)
    started, release = asyncio.Event(), asyncio.Event()

    async def process(**kwargs):
        started.set()
        await release.wait()
        return {"reaction": "Ответ", "personality_delta": []}

    monkeypatch.setattr(conversation_service, "process_answer", process)
    first = asyncio.create_task(rig.feed("Запись", 3))
    await asyncio.wait_for(started.wait(), 1)
    update = Update.model_validate({"update_id": 4, "callback_query": {
        "id": "old-button", "chat_instance": "chat", "data": "ask:work",
        "from": {"id": rig.uid, "is_bot": False, "first_name": "Владелец"},
        "message": {"message_id": old_menu, "date": 10, "chat": {"id": rig.uid, "type": "private"}},
    }})
    await rig.dp.feed_update(rig.bot, update)
    assert not first.done()
    release.set()
    await first


@pytest.mark.asyncio
async def test_different_users_do_not_cancel_each_other(rig):
    first_started, second_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work(started):
        started.set()
        await release.wait()
        request_runtime.check()

    async def run(uid, started):
        userctx.set_user(uid)
        await request_runtime.run(rig.bot, uid, "message:1", lambda: work(started))

    first = asyncio.create_task(run(rig.uid, first_started))
    second = asyncio.create_task(run(rig.uid + 1_000_000, second_started))
    await asyncio.wait_for(asyncio.gather(first_started.wait(), second_started.wait()), 1)
    assert not first.done() and not second.done()
    release.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_storage_failure_before_llm_is_visible(rig, monkeypatch):
    from bot.errors import VaultError

    def fail(**kwargs):
        raise VaultError("disk failure")

    monkeypatch.setattr(conversation_service.session_log, "append_required", fail)
    reaction = AsyncMock()
    monkeypatch.setattr(conversation_service, "process_answer", reaction)
    await rig.feed("Запись", 1)
    reaction.assert_not_awaited()
    assert [m.text for m in rig.calls if isinstance(m, SendMessage)] == [request_runtime.FAILURE_MESSAGE]


@pytest.mark.asyncio
async def test_recovery_work_can_be_interrupted_by_help(rig, monkeypatch):
    session.start(domain="everyday")
    event = conversation_service.prepare_probe_answer("До рестарта", event_kind="note")["event"]
    state = request_runtime.load_state()
    request_runtime.bot_state(state, 1)["latest"] = {
        "id": "recovery", "status": "interrupted", "raw_event_id": event["event_id"],
    }
    request_runtime.save_state(state)
    started = asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(recovery, "classify_mood", block)
    task = asyncio.create_task(request_runtime.run(
        rig.bot, rig.uid, "recovery", lambda: recovery.process_pending_on_startup(rig.bot, rig.uid), resume=True,
    ))
    await asyncio.wait_for(started.wait(), 1)
    await rig.feed("/help", 2)
    await task
    assert not request_runtime.can_recover(1, event["event_id"])


@pytest.mark.asyncio
async def test_offline_backlog_saves_all_but_generates_only_last(rig, monkeypatch):
    batches = []
    for i, text in enumerate(["A", "B"], 1):
        batches.append(Update.model_validate({"update_id": i, "message": {
            "message_id": i, "date": 10, "chat": {"id": rig.uid, "type": "private"},
            "from": {"id": rig.uid, "is_bot": False, "first_name": "Владелец"}, "text": text,
        }}))
    monkeypatch.setattr(rig.bot, "get_updates", AsyncMock(side_effect=[batches, []]))
    process = AsyncMock(return_value={"reaction": "Ответ B", "personality_delta": []})
    monkeypatch.setattr(conversation_service, "process_answer", process)
    await recovery.process_offline_backlog(rig.bot, rig.dp)
    await request_runtime._active[(1, rig.uid)].task
    assert [c.kwargs["answer"] for c in process.await_args_list] == ["B"]
    assert len([e for e in session_log.iter_events() if e["role"] == "user"]) == 2


@pytest.mark.asyncio
async def test_waiting_id_write_failure_cleans_up_using_memory(rig, monkeypatch):
    original = request_runtime.save_state

    def save(state, **options):
        if request_runtime.bot_state(state, 1).get("waiting"):
            raise OSError("disk unavailable")
        original(state, **options)

    monkeypatch.setattr(request_runtime, "save_state", save)
    monkeypatch.setattr(conversation_service, "process_answer", AsyncMock(return_value={"reaction": "Ответ", "personality_delta": []}))
    await rig.feed("Запись", 1)
    assert [type(m) for m in rig.calls] == [SendMessage, SendChatAction, DeleteMessage, SendMessage]
    assert rig.calls[-1].text == "Ответ"


@pytest.mark.asyncio
async def test_leta_duplicate_does_not_delete_new_data(rig, monkeypatch):
    monkeypatch.setattr(handlers, "LETA_CHAT_PURGE_DELAY_SECONDS", 0)
    command = handlers.deletion_service.confirmation_command(rig.uid)
    await rig.feed(command, 1)
    monkeypatch.setattr(conversation_service, "process_answer", AsyncMock(return_value={"reaction": "Ответ", "personality_delta": []}))
    await rig.feed("После очистки", 2)
    events = session_log.iter_events()
    await rig.feed(command, 1)
    assert session_log.iter_events() == events
    assert events[0]["text"] == "После очистки"


@pytest.fixture
def minimal(rig, monkeypatch, stub_completion):
    monkeypatch.setattr(config, "TELEGRAM_MINIMAL", True)
    monkeypatch.setattr(voice_service, "select_mask", llm.select_mask)
    rig.requests = []

    async def respond(task, messages, temperature):
        rig.requests.append((task, messages))
        if task == "select_mask":
            return {"mask": "lunar", "reason": "context", "evidence": ""}
        if task == "process":
            return {"personality_delta": []}
        if task == "collector":
            return {"reaction": "Возьму.", "exhibit": {"title": "Крошки", "fragment": "Батон"}}
        if task == "lisa-diary":
            return {"text": "Секретная страница"}
        assert task == "reaction"
        return {"reaction": "Вариант " + str(len(rig.requests))}

    stub_completion(respond)
    return rig


@pytest.mark.asyncio
async def test_minimal_menu_and_old_buttons(minimal):
    from bot.commands import STUDIO_COMMANDS

    for i, cmd in enumerate(STUDIO_COMMANDS, 10):
        await minimal.feed("/" + cmd.command, i)
        assert "/cleancontext" in minimal.calls[-1].text
    await minimal.tap("ask:any", 45, 22)
    await minimal.feed("/mask", 23)
    await minimal.feed("/dnevnik", 24)
    await minimal.feed("/collection", 25)
    assert not minimal.requests and not session_log.iter_events()


@pytest.mark.asyncio
async def test_minimal_variants_and_books(minimal):
    await minimal.feed("Батон")
    first = telegram_voices.button_id()
    assert first and len(minimal.calls[-1].reply_markup.inline_keyboard) == 3
    assert [task for task, _ in minimal.requests] == ["select_mask", "process", "reaction"]
    assert "CURRENT_MOOD" not in str(minimal.requests[0]) and "current_message_mood" not in str(minimal.requests[0])
    initial = minimal.requests[-1][1][1]
    assert "CURRENT_MESSAGE_ANALYSIS" not in str(initial)
    await minimal.tap("voice:collector", first, 2, sender=minimal.uid + 1)
    await minimal.tap("voice:lunar", first, 3)
    assert len(minimal.requests) == 3
    await minimal.tap("voice:collector", first, 4)
    second = telegram_voices.button_id()
    assert second != first and minimal.requests[-1][1][1] == initial
    await minimal.tap("voice:envy", first, 5)
    assert len(minimal.requests) == 4
    await minimal.tap("voice:monday", second, 6)
    assert minimal.requests[-1][1][1] == initial
    assert session.get().voice_replies == 1 and session.get().last_question == "Вариант 5"
    assert [e["text"] for e in session_log.conversation(session_log.iter_events())] == ["Батон", "Вариант 5"]
    assert len(telegram_books.collection()) == 1
    await minimal.feed("/collection", 7)
    assert "Крошки" in minimal.calls[-1].text
    await minimal.tap("book:source:0:0", 77, 8)
    assert minimal.calls[-1].text == "Батон" and len(minimal.requests) == 5
    await minimal.feed("/dnevnik", 9)
    assert "Секретная страница" in minimal.calls[-1].text
    diary = json.loads(minimal.requests[-1][1][1]["content"])
    assert diary["conversation"][0]["mask"] == "Monday"
    await minimal.feed("/dnevnik", 10)
    assert len(minimal.requests) == 6
    session.restore_all(only_uid=minimal.uid)
    await minimal.feed("Свежий", 11)
    latest = str(minimal.requests[6:])
    assert "Вариант 5" in latest and "Возьму." not in latest and "Вариант 3" not in latest
    assert "Секретная страница" not in latest and "Крошки" not in latest
    await minimal.feed("/dnevnik", 12)
    data = json.loads(minimal.requests[-1][1][1]["content"])
    assert len(data["conversation"]) == 1 and len(data["pages"]) == 1
    await minimal.tap("book:dnevnik:0:0", 93, 13)
    assert "1 / 2" in str(minimal.calls[-1].reply_markup)
    old = telegram_voices.button_id()
    await minimal.feed("/cleancontext", 14)
    assert minimal.calls[-1].text == "Начнём сначала."
    session.restore_all(only_uid=minimal.uid)
    await minimal.tap("voice:collector", old, 15)
    assert not telegram_voices.button_id() and len(minimal.requests) == 10
    await minimal.feed({"text": "Сад", "reply_to_message": {
        "message_id": old, "date": 10, "chat": {"id": minimal.uid, "type": "private"},
    }}, 16)
    await minimal.feed("/dnevnik", 17)
    data = json.loads(minimal.requests[-1][1][1]["content"])
    assert not data["pages"] and data["conversation"][0]["author"] == "Сад"
    assert "Батон" not in str(minimal.requests[10:]) and "Свежий" not in str(minimal.requests[10:])
    assert len(telegram_books.pages()) == 3 and len(telegram_books.collection()) == 1


@pytest.mark.asyncio
async def test_minimal_busy_and_cancel(minimal, monkeypatch):
    await minimal.feed("Запись")
    mid = telegram_voices.button_id()
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Event().wait()

    generate = AsyncMock(side_effect=blocked)
    monkeypatch.setattr(llm, "telegram_reaction", generate)
    pending = asyncio.create_task(minimal.tap("voice:envy", mid, 2))
    await asyncio.wait_for(started.wait(), 2)
    await minimal.tap("voice:monday", mid, 3)
    await minimal.feed("/ask", 4)
    assert not pending.done() and generate.await_count == 1
    await minimal.feed("/cleancontext", 5)
    await pending
    assert session.get().last_question == "" and not telegram_voices.button_id()
    assert len(session_log.iter_events()) == 2


@pytest.mark.asyncio
async def test_minimal_retry_and_long_variants(minimal, monkeypatch):
    from bot.errors import LLMError

    await minimal.feed("Батон")
    first = telegram_voices.button_id()
    with monkeypatch.context() as patch:
        patch.setattr(llm, "generate_json", AsyncMock(side_effect=LLMError("offline")))
        await minimal.tap("voice:collector", first, 2)
        await minimal.feed("/dnevnik", 3)
        assert first == telegram_voices.button_id()
        assert session.get().last_question == "Вариант 3"
        assert not telegram_books.pages() and not telegram_books.collection()
    await minimal.feed("/dnevnik", 4)
    assert len(telegram_books.pages()) == 1
    await minimal.tap("voice:collector", first, 5)
    await minimal.tap("voice:envy", telegram_voices.button_id(), 6)
    await minimal.tap("voice:collector", telegram_voices.button_id(), 7)
    assert len(telegram_books.collection()) == 1
    assert sum("exhibit" in e["metadata"] for e in session_log.iter_events()) == 1
    monkeypatch.setattr(llm, "telegram_reaction", AsyncMock(return_value={"reaction": "я"*4100}))
    await minimal.tap("voice:observer", telegram_voices.button_id(), 8)
    parts = [call for call in minimal.calls if isinstance(call, SendMessage) and set(call.text) == {"я"}]
    assert len(parts) == 2 and not parts[0].reply_markup and parts[1].reply_markup
    assert session.get().last_question == "я"*4100
    session.restore_all(only_uid=minimal.uid)
    await minimal.feed("/dnevnik", 9)
    assert len(telegram_books.pages()) == 1
    assert len(telegram_books.collection()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 3, 4, 5, 6, 8, 20])
async def test_memory_pages_survive_partial_success(as_user, count, stub_completion):
    from bot import telegram_ids
    from bot.services import apples, dialogue_memory

    bot_id = telegram_ids.current_bot_id()
    edition = apples.baseline()
    for n in range(count):
        session_log.append_required(session_id=session.start().id, role="user", kind="note", message_id=n+1,
                                    text=f"Сообщение {n}", metadata={"dialogue": True})
    model = AsyncMock(return_value={"items": []})
    stub_completion(model)
    if count == 6:
        model.side_effect = [{"items": []}, {}, {}, {"items": []}]
        assert not await dialogue_memory.refresh(bot_id, edition)
        assert model.await_count == 3
    assert await dialogue_memory.refresh(bot_id, edition)
    assert await dialogue_memory.refresh(bot_id, edition)
    assert model.await_count == (count + 3) // 4 + (2 if count == 6 else 0)
    if count == 6:
        assert [len(json.loads(c.args[1][1]["content"])) for c in model.await_args_list] == [4, 2, 2, 2]
    model.side_effect = None
    session_log.append_required(session_id=session.start().id, role="user", kind="note", message_id=count+1,
                                text="Новая запись", metadata={"dialogue": True})
    await dialogue_memory.refresh(bot_id, edition)
    assert json.loads(model.await_args.args[1][1]["content"]) == [{"turn": 0, "user": "Новая запись"}]


@pytest.mark.asyncio
async def test_index_compacts_seen_without_replaying_old_messages_or_buttons(as_user):
    state = request_runtime.load_state()
    record = request_runtime.bot_state(state, 1)
    record["seen"] = ["tap:early", *(f"message:{n}" for n in range(10000))]
    request_runtime.save_state(state)
    reloaded = request_runtime.load_state()
    assert len(request_runtime.bot_state(reloaded, 1)["seen"]) <= request_runtime.RECENT_IDS
    assert (userctx.user_root() / "_request.json").stat().st_size < 4096
    edit = AsyncMock(return_value=True)
    work = AsyncMock()
    assert not await request_runtime.run(SimpleNamespace(id=1), as_user, "message:1", work)
    assert not await request_runtime.edit_controls(1, as_user, "tap:early", edit)
    work.assert_not_awaited()
    edit.assert_not_awaited()
    assert await request_runtime.edit_controls(2, as_user, "tap:early", edit)
    assert await request_runtime.edit_controls(1, as_user, "tap:new", edit)
    assert not await request_runtime.edit_controls(1, as_user, "tap:new", edit)
    assert (1, as_user) not in request_runtime._locks


def test_interrupted_index_migration_does_not_truncate_old_record(as_user, monkeypatch):
    from bot.id_index import IdIndex

    ids = [f"message:{n}" for n in range(100)]
    state = {"bots": {"1": {"seen": ids.copy()}}}
    path = userctx.user_root() / "_request.json"
    path.write_text(json.dumps(state))

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(IdIndex, "add", fail)
    with pytest.raises(OSError):
        request_runtime.save_state(state)
    assert request_runtime.load_state()["bots"]["1"]["seen"] == ids
    assert state["bots"]["1"]["seen"] == ids
