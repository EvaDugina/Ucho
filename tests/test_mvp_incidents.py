"""Инциденты личного чата, восстановление и границы диагностики Telegram."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_admin_expansion import rig as rig_fixture
from test_apples import CHOSEN, REACTION
from test_groups import OWNER
from test_mvp_telegram import attach
from test_mvp_telegram import dm as admin_update
from test_owner import click, mount, private
from test_preflight_boundaries import backlog, dm, drain, uncertain
from test_preflight_boundaries import separate_vault as separate_vault
from test_preflight_boundaries import tg as tg_fixture
from test_war import TEXT

from bot import config, lisa_mode, main, recovery, session, session_log, userctx
from bot import request_runtime as rr
from bot.errors import LLMError
from bot.intake import DurableDispatcher
from bot.owner.war import pending_input
from bot.services import apples, dialogue_pause, private_delivery, returns, war_news

tg = tg_fixture
rig = rig_fixture
pytestmark = pytest.mark.asyncio


def startup(tg, monkeypatch):
    # Настоящие main.run_bot, миграция, маршруты, запуск восстановления.
    # Изолируем Telegram, системные фоновые службы и настройку логов pytest.
    for key, value in dict(
        OWNER_TELEGRAM_ID=tg.uid,
        BACKUP_ENABLED=False,
        STARTUP_RECOVERY_ENABLED=True,
        GROUPS_ENABLED=False,
        configure_logging=lambda *a: None,
        setup_commands=AsyncMock(),
        start_scheduler=lambda *a, **kw: None,
    ).items():
        monkeypatch.setattr(main, key, value)
    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", tg.uid)
    monkeypatch.setattr(main.router, "_parent_router", None)
    polling = AsyncMock()
    monkeypatch.setattr(DurableDispatcher, "start_polling", polling)
    tg.bot.get_updates = AsyncMock(return_value=[])
    return polling


@pytest.mark.parametrize("missing", [False, True])
async def test_legacy_boot(tg, monkeypatch, missing):
    polling = startup(tg, monkeypatch)
    session.start()
    session.enqueue_answer("фрагмент", source="note", message_id=70)
    assert session.has_queued()
    if missing:
        (file,) = session_log._sessions_dir().glob("*.jsonl")
        file.rename(file.with_suffix(".saved"))
    session.persist_required()
    session._active.pop(tg.uid, None)
    monkeypatch.setattr(apples, "generate", AsyncMock(return_value={"mask": "plain", "text": "Да"}))
    await main.run_bot(tg.bot)
    assert polling.await_count == 1 and tg.bot.get_updates.await_count == 1
    if missing:
        assert dialogue_pause.paused(tg.bot.id, tg.uid)


@pytest.mark.parametrize("unfinished", [False, True])
async def test_damaged_current_session(tg, monkeypatch, stub_completion, unfinished):
    if unfinished:
        started = asyncio.Event()

        async def blocked(*a, **kw):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(apples, "generate", blocked)
        with rr.defer():
            await tg.feed({"text": "Вчера", "message_id": 300})
        await asyncio.wait_for(started.wait(), 5)
        assert session.get().pending_answer_event_id
    else:
        stub_completion(AsyncMock(side_effect=[CHOSEN, REACTION]))
        await tg.feed({"text": "Вчера", "message_id": 300})
    await rr.shutdown()
    path = userctx.user_root() / "_session.json"
    assert path.exists()
    path.write_text('{"id":')
    session._active.pop(tg.uid, None)
    model = AsyncMock(return_value={"mask": "plain", "text": "Ответ"})
    monkeypatch.setattr(apples, "generate", model)
    polling = startup(tg, monkeypatch)

    async def live(bot, **kw):
        await main.router.parent_router._process_update(bot, dm(tg.uid, 301, "Сегодня"))
        await drain()

    polling.side_effect = live
    await main.run_bot(tg.bot)
    assert (
        path.read_text() == '{"id":'
        and not model.await_count
        and dialogue_pause.paused(tg.bot.id, tg.uid)
    )


async def test_legacy_dedup_compatibility(tg, stub_completion):
    path = userctx.user_root() / "_request.json"
    path.write_text(json.dumps({"bots": {str(tg.bot.id): {"seen": ["message:123"]}}}))
    model = AsyncMock(side_effect=[CHOSEN, REACTION])
    stub_completion(model)
    await backlog(tg, [dm(tg.uid, 123, "Повтор"), dm(tg.uid, 124, "Новый")])
    assert [r["text"] for r in session_log.iter_events() if r["role"] == "user"] == ["Новый"]
    assert model.await_count == 2


async def test_one_failure_does_not_strand_live_message(tg, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(returns, "RETRY_SECONDS", 0)
    attempts = []

    async def generate(mode, **kw):
        attempts.append(kw["text"])
        if len(attempts) == 1:
            started.set()
            await release.wait()
            raise LLMError("synthetic service outage")
        return {"mask": "plain", "text": "готово"}

    monkeypatch.setattr(apples, "generate", generate)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(tg.uid, 10, "Старое")], []])
    assert await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await asyncio.wait_for(started.wait(), 5)
    ingress = DurableDispatcher()
    ingress.feed_update = main.router.parent_router.feed_update
    await ingress._process_update(tg.bot, dm(tg.uid, 11, "Живое"))
    release.set()
    await drain()
    await asyncio.sleep(0)
    rec = rr.bot_state(rr.load_state(), tg.bot.id)
    assert attempts == ["Старое", "Старое", "Живое"]
    assert "message:11" in rec["seen"] and not rec.get("returns")
    assert [e["text"] for e in session_log.iter_events() if e["role"] == "assistant"] == [
        "готово",
        "готово",
    ]
    assert not rr._active and not rr._background


@pytest.mark.parametrize(
    "draft, navigation",
    [
        (False, None),
        (False, "/admin"),
        (True, "/admin"),
        (False, "/send"),
        (False, "/waiting аргумент"),
        (False, "/war"),
        (True, "/war"),
        (False, "/news"),
        (True, "/news"),
    ],
)
async def test_pending_war_after_admin_panel(rig, monkeypatch, draft, navigation):
    await rr.shutdown()
    attach(rig, monkeypatch)
    if draft:
        await rig.active()
        await private(rig, "/send")
        await click(rig, "Группа")
        await click(rig, "Новости")
    else:
        await private(rig, "/news")
    await click(rig, "Прислать свою")
    started = asyncio.Event()

    async def read(*a):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(war_news, "manual", read)
    entry = DurableDispatcher()
    entry.feed_update = rig.dp.feed_update
    await entry._process_update(rig.bot, admin_update(888, TEXT))
    await asyncio.wait_for(started.wait(), 5)
    await rr.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    rig.bot.get_updates = AsyncMock(return_value=[])
    await recovery.process_offline_backlog(rig.bot, rig.dp)
    step = pending_input(rig.bot.id, OWNER)
    assert step and step["step"] == "started"
    decision = rig.sent[-1][0]
    if navigation:
        await private(rig, navigation)
    after = pending_input(rig.bot.id, OWNER)
    manual = AsyncMock(side_effect=war_news.Unreadable)
    monkeypatch.setattr(war_news, "manual", manual)
    await click(rig, "Продолжить", decision)
    assert after == step and bool(step["target"]) == draft and manual.await_count == 1
    await click(rig, "Продолжить", decision)
    assert manual.await_count == 1


async def test_structural_damage(tg, monkeypatch):
    session.start()
    session.persist_required()
    state = rr.load_state()
    r = rr.bot_state(state, tg.bot.id)
    r["latest"].update(id="message:41", status="failed", entry={"context": {}})
    rr.save_state(state)
    polling = startup(tg, monkeypatch)
    await main.run_bot(tg.bot)
    assert polling.await_count == 1 and dialogue_pause.paused(tg.bot.id, tg.uid)


@pytest.mark.parametrize("invalid_span", [True, False])
async def test_redaction_model_format(tg, caplog, stub_completion, invalid_span):
    mark = "SIMULATED_PRIVATE_INPUT_274"
    invalid = dict(REACTION, spans=[dict(type="spoiler", text=mark)]) if invalid_span else {"wrong": mark}
    model = AsyncMock(side_effect=[CHOSEN, invalid, invalid])
    stub_completion(model)
    with caplog.at_level(logging.INFO):
        await tg.feed(mark)
    assert model.await_count == 3 and not any(mark in m.text for m in tg.calls)
    assert not any(mark in logging.Formatter().format(r) for r in caplog.records)


async def test_redaction_transport(tg, caplog):
    mark = "SIMULATED_PRIVATE_DIAGNOSTIC_311"
    entry = DurableDispatcher()

    async def fail(bot, update, **kwargs):
        raise TelegramBadRequest(method=SendMessage(chat_id=tg.uid, text="проверка"), message=mark)

    entry.feed_update = fail
    with caplog.at_level(logging.WARNING):
        await entry._process_update(tg.bot, dm(tg.uid, 41, "Текст"))
    hits = [r.name for r in caplog.records if mark in logging.Formatter().format(r)]
    assert not hits


async def test_trace_physical_writes_and_replay(tg, stub_completion):
    trace = []

    async def model(task, messages, **kwargs):
        trace.append(task)
        rows = session_log.iter_events()
        assert len(rows) == 1 and rows[0]["role"] == "user"
        return CHOSEN if len(trace) == 1 else REACTION

    stub_completion(model)
    raw = dm(tg.uid, 53, "Здравствуйте")
    dp = main.router.parent_router
    await dp.feed_raw_update(tg.bot, raw.model_dump(by_alias=True, mode="json", exclude_none=True))
    await dp.feed_update(tg.bot, raw)
    assert trace == ["lisa_choose", "lisa_dialogue"] and len(session_log.iter_events()) == 2
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 1


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
async def test_unreadable_id_index(tg, online, stub_completion, damaged):
    from types import SimpleNamespace

    from bot.repositories import request_state as journal

    state = rr.load_state()
    record = rr.bot_state(state, tg.bot.id)
    record["seen"] = [f"message:{n}" for n in range(90)]
    rr.save_state(state)
    assert journal._seen(record, tg.bot.id, "message:2")
    broken = userctx.user_root() / ".ucho/requests.sqlite3"
    if damaged:
        broken.write_bytes(b"broken test file")
    ingress = DurableDispatcher()
    model = AsyncMock(side_effect=[CHOSEN, REACTION] * 2)
    stub_completion(model)
    if online:
        ingress.feed_update = main.router.parent_router.feed_update
    messages = [dm(tg.uid, 101, "Письмо"), dm(tg.uid + 90, 102, "Сосед")]

    async def updates(*args, **kwargs):
        for msg in messages:
            yield msg

    if online:
        tg.bot.me = AsyncMock(return_value=SimpleNamespace(username="bot", full_name="bot"))
        ingress._listen_updates = updates
        await ingress._polling(tg.bot, handle_as_tasks=False)
        await drain()
    else:
        await backlog(tg, messages)
    queued = (dialogue_pause.folder(tg.bot.id, tg.uid) / "input-101.json").is_file()
    healthy = any(m.chat_id == tg.uid + 90 and m.text == REACTION["text"] for m in tg.calls)
    assert queued == damaged and healthy


async def test_pause_survives_bad_reopen(tg):
    state = rr.load_state()
    record = rr.bot_state(state, tg.bot.id)
    sid = "a" * 32
    record["returns"] = [{"sid": sid, "messages": [sid + ":000001"]}]
    rr.save_state(state)
    await backlog(tg, [])
    assert dialogue_pause.paused(tg.bot.id, tg.uid)
    dialogue_pause.hold(tg.bot, tg.uid, dm(tg.uid, 210, "Сохранить").message.as_(tg.bot))
    try:
        ok = await dialogue_pause.reopen(tg.bot, tg.uid)
    except (KeyError, ValueError):
        ok = False
    assert not ok and dialogue_pause.paused(tg.bot.id, tg.uid)


@pytest.mark.parametrize("online", [False, True])
async def test_raw_update_is_not_logged(tg, caplog, monkeypatch, online, tmp_path):
    from io import StringIO

    from aiogram.methods import GetUpdates
    from aiogram.utils.backoff import Backoff

    from bot.logging_setup import LOG_FORMAT, configure_logging
    from bot.telegram_session import TelegramSession

    mark = "SYNTHETIC_CORRESPONDENCE_171"
    session_api = TelegramSession()
    event = dm(tg.uid, 201, mark).model_dump(mode="json", exclude_none=True, by_alias=True)
    response = json.dumps({"ok": True, "result": [event, {"update_id": "invalid"}]})

    async def broken(*args, **kwargs):
        return session_api.check_response(tg.bot, GetUpdates(), 200, response)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        if online:
            tg.bot.session.side_effect = broken
            tg.bot.session.timeout = 30
            monkeypatch.setattr(Backoff, "asleep", AsyncMock(side_effect=asyncio.CancelledError))
            async for _ in stop_after_first(tg.bot):
                pass
        else:
            tg.bot.get_updates = AsyncMock(side_effect=broken)
            assert not await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await session_api.close()
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert records
    hits = [r.name for r in records if mark in logging.Formatter(LOG_FORMAT).format(r)]
    # Пропускаем копии записей через штатные обработчики в изолированном каталоге.
    import copy

    root = logging.getLogger()
    previous, level = root.handlers[:], root.level
    stream = StringIO()
    root.handlers = []
    try:
        configure_logging("INFO", log_dir=tmp_path, stream=stream)
        for record in records:
            item = copy.copy(record)
            item.exc_text = None
            root.handle(item)
        from aiogram.exceptions import TelegramNetworkError

        problem = TelegramNetworkError(method=GetUpdates(), message=mark)
        try:
            raise RuntimeError("wrapped " + mark) from problem
        except RuntimeError:
            root.exception("failure %s", mark)
        root.warning("connection %s", problem)
        assert "TelegramNetworkError" in stream.getvalue()
        console_hit = mark in stream.getvalue()
        file_hit = mark in (tmp_path / "bot.log").read_text("utf-8")
    finally:
        for h in root.handlers:
            h.close()
        root.handlers = previous
        root.setLevel(level)
    assert not hits and not (console_hit or file_hit)


async def stop_after_first(bot):
    try:
        async for item in DurableDispatcher._listen_updates(bot):
            yield item
            break
    except asyncio.CancelledError:
        return


@pytest.mark.parametrize("button_first", [False, True])
async def test_paused_owner_waiting_button(rig, monkeypatch, button_first):
    from types import SimpleNamespace

    from aiogram.types import Update
    from test_groups import user

    from bot.services import waiting_messages

    await rr.shutdown()
    attach(rig, monkeypatch)
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(waiting_messages, "generate_finding", hang)
    entry = DurableDispatcher()
    entry.feed_update = rig.dp.feed_update
    await entry._process_update(rig.bot, admin_update(899, "/waiting"))
    await asyncio.wait_for(started.wait(), 5)
    await rr.shutdown()
    mount(rig)
    attach(rig, monkeypatch)
    rig.bot.get_updates = AsyncMock(return_value=[])
    await recovery.process_offline_backlog(rig.bot, rig.dp)
    msg = rig.sent[-1][0]
    button = next(
        b for line in msg.reply_markup.inline_keyboard for b in line if b.text == "Продолжить"
    )
    entry.feed_update = rig.dp.feed_update
    (userctx.root_for(OWNER) / "_request.json").write_text("{")
    if not button_first:
        await entry._process_update(rig.bot, admin_update(910, "Сохранить"))
        assert dialogue_pause.paused(rig.bot.id, OWNER)
    model = AsyncMock(return_value=SimpleNamespace(terminal_text=lambda: "Маркер ответа"))
    monkeypatch.setattr(waiting_messages, "generate_finding", model)
    query = Update.model_validate(
        {
            "update_id": 911,
            "callback_query": {
                "id": "911",
                "from": user(OWNER),
                "chat_instance": "s",
                "message": msg,
                "data": button.callback_data,
            },
        }
    )
    entry.feed_update = rig.dp.feed_update
    await entry._process_update(rig.bot, query)
    await asyncio.gather(*list(rr._background))
    assert model.await_count == 0 and rig.sent[-1][0].text != "Маркер ответа"
    assert dialogue_pause.paused(rig.bot.id, OWNER)
    await entry._process_update(rig.bot, admin_update(912, "/admin"))
    assert "Данные сверены" in str(rig.sent[-1][0].reply_markup)
    await click(rig, "Данные сверены · продолжить")
    assert dialogue_pause.paused(rig.bot.id, OWNER)
    assert "Не удалось подтвердить" in rig.sent[-1][0].text


async def test_stale_reply_does_not_resend(tg, stub_completion):
    parent = await uncertain(tg, stub_completion, legacy=True)
    await backlog(tg, [dm(tg.uid, 2110, "нет", parent), dm(tg.uid, 2111, "да", parent)])
    assert private_delivery.current(tg.bot.id)["status"] == "declined"
    assert sum(m.text == REACTION["text"] for m in tg.calls) == 0


async def test_provider_alert_and_logs(tg, caplog, monkeypatch, tmp_path):
    from unittest.mock import Mock

    import httpx
    from openai import APIStatusError

    from bot import llm

    markers = ["SIMULATED_PROMPT_207", "SIMULATED_BODY_208", "SIMULATED_KEY_209"]
    req = httpx.Request(
        "POST",
        "https://example.invalid/v1/chat/completions",
        headers={"Authorization": "Bearer " + markers[-1]},
    )
    body = {"error": {"message": markers[1]}}
    resp = httpx.Response(402, request=req, json=body)
    failure = APIStatusError(" ".join(markers), response=resp, body=body)
    create = AsyncMock(side_effect=failure)
    monkeypatch.setattr(llm, "_billing_alert_state_path", tmp_path / "billing-test.json")
    monkeypatch.setattr(llm, "_models_for", lambda task: ("probe",))
    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    audit_log = Mock()
    monkeypatch.setattr(llm.vault, "append_log", audit_log)
    llm.set_billing_notifier(lambda: main._send_billing_alert(tg.bot))
    try:
        with caplog.at_level(logging.INFO):
            with pytest.raises(LLMError) as exc:
                await llm._completion(
                    "lisa_dialogue", [{"role": "user", "content": markers[0]}], 0.2
                )
    finally:
        llm.set_billing_notifier(None)
    assert exc.value.billing and create.await_count == 1 and audit_log.called
    assert [m.text for m in tg.calls] == [main.BILLING_ALERT]
    logs = [logging.Formatter().format(r) for r in caplog.records]
    logs.extend([str(audit_log.call_args_list), exc.value.user_message, tg.calls[-1].text])
    hits = sum(marker in line for marker in markers for line in logs)
    assert not hits


@pytest.mark.parametrize("restart,permanent", [(False, False), (True, False), (False, True)])
async def test_bounded_failure_advances_queue(tg, monkeypatch, restart, permanent):
    first = asyncio.Event()
    release = asyncio.Event()
    texts = []

    async def generate(mode, **kw):
        texts.append(kw["text"])
        assert lisa_mode.current() == (kw["text"] == "Второе")
        if kw["text"] == "Первое":
            first.set()
            await release.wait()
            raise LLMError("test", retryable=not permanent)
        return {"mask": "plain", "text": "Второй ответ"}

    monkeypatch.setattr(apples, "generate", generate)
    monkeypatch.setattr(returns, "RETRY_SECONDS", 30 if restart else 0)
    tg.bot.get_updates = AsyncMock(side_effect=[[dm(tg.uid, 1, "Первое")], []])
    await recovery.process_offline_backlog(tg.bot, DurableDispatcher())
    await asyncio.wait_for(first.wait(), 5)
    await tg.feed({"message_id": 2, "text": "Второе"})
    assert lisa_mode.change(True, 0)
    release.set()
    if restart:
        for _ in range(200):
            queue = rr.bot_state(rr.load_state(), tg.bot.id)["returns"]
            if queue[0].get("retry_at"):
                break
            await asyncio.sleep(0.01)
        assert queue[0]["retry_at"] and len(queue) == 2
        await rr.shutdown()
        session._active.pop(tg.uid, None)
        monkeypatch.setattr(returns, "RETRY_SECONDS", 0)
        await backlog(tg, [])
    else:
        await drain()
    await backlog(tg, [])
    assert texts == ["Первое"] * (1 if permanent else 2) + ["Второе"]
    assert not returns.queued(tg.bot.id)
    assert sum(m.text == "Второй ответ" for m in tg.calls) == 1
    assert sum(m.text == LLMError("test").lisa_reply for m in tg.calls) == 1


async def test_missing_index_stays_paused_until_restored(tg, stub_completion):
    state = rr.load_state()
    record = rr.bot_state(state, tg.bot.id)
    record["seen"] = [f"message:{n}" for n in range(90)]
    rr.save_state(state)
    index = userctx.user_root() / ".ucho/requests.sqlite3"
    saved = index.with_suffix(".saved")
    index.rename(saved)
    model = AsyncMock(side_effect=[CHOSEN, REACTION])
    stub_completion(model)
    await backlog(tg, [dm(tg.uid, 1, "Повтор"), dm(tg.uid, 100, "Теперь")])
    assert dialogue_pause.paused(tg.bot.id, tg.uid) and not model.called
    with pytest.raises(ValueError):
        await dialogue_pause.reopen(tg.bot, tg.uid)
    assert not index.exists() and not session_log.iter_events()
    saved.rename(index)
    assert await dialogue_pause.reopen(tg.bot, tg.uid)
    await backlog(tg, [])
    assert [r["text"] for r in session_log.iter_events() if r["role"] == "user"] == ["Теперь"]
    assert model.await_count == 2


async def test_legacy_check_precedes_first_append(tg, monkeypatch):
    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", tg.uid)
    current = session.start()
    current.queued_answer = {
        "text": "А Б",
        "fragments": [{"text": "А"}, {"text": "Б", "event_id": current.id + ":000002"}],
    }
    session.persist_required()
    source = (userctx.user_root() / "_session.json").read_bytes()
    dialogue_pause.restore_owner(tg.bot, tg.uid)
    assert dialogue_pause.paused(tg.bot.id, tg.uid)
    assert not session_log.iter_events()
    assert (userctx.user_root() / "_session.json").read_bytes() == source
    with pytest.raises(ValueError):
        await dialogue_pause.reopen(tg.bot, tg.uid)
    assert dialogue_pause.paused(tg.bot.id, tg.uid) and not session_log.iter_events()
    current.queued_answer["fragments"].pop()
    current.queued_answer["text"] = "А"
    session.activate(current)
    session.persist_required()
    monkeypatch.setattr(
        apples, "generate", AsyncMock(return_value={"text": "готово", "mask": "plain"})
    )
    assert await dialogue_pause.reopen(tg.bot, tg.uid)
    dialogue_pause.restore_owner(tg.bot, tg.uid)
    assert [e["text"] for e in session_log.iter_events() if e["role"] == "user"] == ["А"]
    assert sum(m.text == "готово" for m in tg.calls) == 1
