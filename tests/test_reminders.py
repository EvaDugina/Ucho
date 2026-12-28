import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from bot import diary, scheduler, telegram_ids, userctx, vault
from bot.services import diary_delivery as delivery


@pytest.fixture
def owner(as_user, monkeypatch):
    monkeypatch.setattr(delivery, "OWNER_TELEGRAM_ID", as_user)
    return as_user


@pytest.fixture
def bot():
    return SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))


def when(day, hour):
    return datetime(2026, 12, day, hour, tzinfo=diary.MOSCOW)


@pytest.mark.asyncio
async def test_miniature_and_due_reminder_share_last_seven_replies(owner, bot, monkeypatch):
    path = userctx.user_root() / "_diary_delivery.json"
    old = [f"Прежняя реплика {i}" for i in range(8)]
    slots = {f"2025-12-{i:02}": {"kind": "margins", "status": "sent", "text": text}
             for i, text in enumerate(old, 1)}
    slots["2025-12-09"] = {"kind": "weekly", "status": "sent", "text": "Личный вывод."}
    manual = {"1:9": {"kind": "telo", "status": "sent", "text": "Я разжала пальцы.", "sending_at": "2026-12-10"}}
    path.write_text(json.dumps({"slots": slots, "manual": manual, "next_margin": "2026-12-11"}), "utf-8")
    replies = ["Забытый колокольчик.", "Остыла зола.", "Поздний иней.", "Сухая трава."]
    generate = AsyncMock(side_effect=replies)
    monkeypatch.setattr(delivery, "margin", generate)

    await delivery.send_manual_reply(bot, owner, 10, kind="margins")
    await delivery.send_manual_reply(bot, owner, 10, kind="margins")  # повтор того же update
    await delivery.send_manual_reply(bot, owner, 11, kind="margins")
    state = json.loads(path.read_text("utf-8"))
    assert state["slots"] == slots and state["next_margin"] == "2026-12-11"
    assert state["manual"]["1:9"] == manual["1:9"]
    assert set(state["manual"]) == {"1:9", "1:10", "1:11"}
    assert all(state["manual"][key]["message_id"] == 42 and state["manual"][key]["telegram_bot_id"] == 1
               for key in ("1:10", "1:11"))

    await delivery.dispatch(bot, now=when(11, 19))
    await delivery.send_manual_reply(bot, owner, 12, kind="margins")
    assert generate.await_args_list == [call((old + replies[:i])[-7:]) for i in range(4)]
    assert bot.send_message.await_args_list == [call(owner, text) for text in replies]


@pytest.mark.asyncio
async def test_first_manual_reply_leaves_sunday_slot_available(owner, bot, monkeypatch):
    path = userctx.user_root() / "_diary_delivery.json"
    monkeypatch.setattr(delivery, "margin", AsyncMock(return_value="Забытая корзина."))
    weekly = AsyncMock(return_value=[{"text": "Воскресный вывод."}])
    monkeypatch.setattr(diary, "weekly", weekly)
    await delivery.send_manual_reply(bot, owner, 10, kind="margins")
    assert "next_margin" not in json.loads(path.read_text("utf-8"))
    weekly.assert_not_awaited()
    await delivery.dispatch(bot, now=when(13, 10))
    weekly.assert_awaited_once_with(when(13, 10), [])
    assert bot.send_message.await_args_list == [call(owner, "Забытая корзина."), call(owner, "Воскресный вывод.")]


@pytest.mark.asyncio
async def test_rate_limited_reminder_retries_after_manual_reply(owner, bot, monkeypatch):
    path = userctx.user_root() / "_diary_delivery.json"
    path.write_text(json.dumps({"slots": {}, "next_margin": "2026-12-11"}), "utf-8")
    generate = AsyncMock(side_effect=["Вечерний снег.", "Утренний лёд."])
    monkeypatch.setattr(delivery, "margin", generate)
    bot.send_message.side_effect = [
        TelegramRetryAfter(method=SendMessage(chat_id=owner, text="Вечерний снег."), message="wait", retry_after=1),
        SimpleNamespace(message_id=20), SimpleNamespace(message_id=21),
    ]
    with pytest.raises(TelegramRetryAfter):
        await delivery.dispatch(bot, now=when(11, 19))
    await delivery.send_manual_reply(bot, owner, 10, kind="margins")
    assert json.loads(path.read_text("utf-8"))["next_margin"] == "2026-12-11"
    await delivery.dispatch(bot, now=when(11, 20))
    assert generate.await_args_list == [call([]), call([])]
    assert bot.send_message.await_args_list == [
        call(owner, "Вечерний снег."), call(owner, "Утренний лёд."), call(owner, "Вечерний снег."),
    ]


@pytest.mark.asyncio
async def test_miniature_uncertain_send_is_not_repeated(owner, bot, monkeypatch):
    generate = AsyncMock(return_value="Снежная крупа.")
    monkeypatch.setattr(delivery, "margin", generate)
    bot.send_message.side_effect = TimeoutError("after send")
    with pytest.raises(TimeoutError):
        await delivery.send_manual_reply(bot, owner, 12, kind="margins")
    await delivery.send_manual_reply(bot, owner, 12, kind="margins")
    generate.assert_awaited_once_with([])
    bot.send_message.assert_awaited_once_with(owner, "Снежная крупа.")


@pytest.mark.asyncio
async def test_sunday_empty_week_one_margin_even_after_restart(owner, bot, monkeypatch):
    weekly = AsyncMock(return_value=[])
    monkeypatch.setattr(diary, "weekly", weekly)
    monkeypatch.setattr(delivery, "margin", AsyncMock(return_value="Скатерть помнит складку."))
    await delivery.dispatch(bot, now=when(13, 9))
    bot.send_message.assert_not_awaited()
    await delivery.dispatch(bot, now=when(13, 10))
    path = userctx.user_root() / "_diary_delivery.json"
    before = path.read_bytes()
    assert json.loads(before)["slots"]["2026-12-13"]["telegram_bot_id"] == 1
    monkeypatch.setattr(telegram_ids, "TELEGRAM_BOT_TOKEN", "2:new")
    await delivery.dispatch(bot, now=when(13, 19))
    assert path.read_bytes() == before
    bot.send_message.assert_awaited_once_with(owner, "Скатерть помнит складку.")
    weekly.assert_awaited_once_with(when(13, 10), [])


@pytest.mark.asyncio
async def test_sunday_keeps_all_observations_and_unverified_ids(owner, bot, monkeypatch, stub_completion):
    facts = [{"id": str(day), "story": "общая", "date": when(day, 12).isoformat(),
              "topic": "встреча", "detail": "планы", "relation": "повторение"} for day in (7, 9)]
    monkeypatch.setattr(diary, "index", AsyncMock(return_value=(facts, True)))
    observations = [{"text": "Наблюдение? " * 110, "sources": ["неизвестный"]} for _ in range(5)]
    provider = AsyncMock(return_value={"observations": observations})
    stub_completion(provider)
    bot.send_message.side_effect = [SimpleNamespace(message_id=i) for i in range(51, 60)]
    await delivery.dispatch(bot, now=when(13, 10))
    provider.assert_awaited_once()
    slot = delivery._load_state()[1]["slots"]["2026-12-13"]
    assert slot["observations"] == [dict(item, story="общая") for item in observations]
    parts = [call.args[1] for call in bot.send_message.await_args_list]
    assert len(parts) > 1
    assert "".join(parts) == slot["text"] == "\n\n".join(item["text"] for item in observations)


@pytest.mark.asyncio
async def test_sunday_failure_retries_and_report_preserves_evening_date(owner, bot, monkeypatch):
    await delivery.dispatch(bot, now=when(11, 9))
    path = userctx.user_root() / "_diary_delivery.json"
    before = json.loads(path.read_text())["next_margin"]
    records = [{"story": "1", "text": "Итог недели.", "sources": ["1", "2"]}]
    monkeypatch.setattr(diary, "weekly", AsyncMock(side_effect=[RuntimeError("offline"), records]))
    with pytest.raises(RuntimeError):
        await delivery.dispatch(bot, now=when(13, 10))
    bot.send_message.assert_not_awaited()
    await delivery.dispatch(bot, now=when(13, 11))
    bot.send_message.assert_awaited_once_with(owner, "Итог недели.")
    assert json.loads(path.read_text())["next_margin"] == before


@pytest.mark.asyncio
async def test_legacy_dates_ignored_and_missed_evenings_do_not_accumulate(owner, bot, monkeypatch):
    legacy = {
        "last_q_num": 7,
        "last_daily_date": "2026-11-27", "last_daily_q_num": 7, "last_daily_session_id": "legacy",
        "daily_interval_days": 5, "next_daily_date": "2026-12-02", "unanswered_followup_date": "2026-12-01",
        "daily_reminder_date": "2026-12-01", "daily_reminder_at": "2026-12-01T19:00:00+03:00",
    }
    path = vault.state_file()
    path.write_text(json.dumps(legacy), encoding="utf-8")
    monkeypatch.setattr(delivery, "margin", AsyncMock(return_value="Свет на краю стола."))
    await delivery.dispatch(bot, now=when(1, 20))
    await delivery.dispatch(bot, now=when(2, 20))
    bot.send_message.assert_not_awaited()
    assert vault.next_q_num() == 8
    assert json.loads(path.read_text("utf-8")) == {**legacy, "last_q_num": 8}
    await delivery.dispatch(bot, now=when(11, 18))
    bot.send_message.assert_not_awaited()
    await delivery.dispatch(bot, now=when(11, 19))
    await delivery.dispatch(bot, now=when(11, 20))
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_uncertain_telegram_result_not_resent(owner, bot, monkeypatch):
    monkeypatch.setattr(diary, "weekly", AsyncMock(return_value=[]))
    monkeypatch.setattr(delivery, "margin", AsyncMock(return_value="Тишина."))
    bot.send_message.side_effect = TimeoutError("after send")
    with pytest.raises(TimeoutError):
        await delivery.dispatch(bot, now=when(13, 10))
    await delivery.dispatch(bot, now=when(13, 11))
    assert bot.send_message.await_count == 1


def test_margin_dates_exclude_sundays():
    for offset in range(21):
        day = when(1, 19).date() + timedelta(days=offset)
        scheduled = day.fromisoformat(delivery.next_margin(day))
        assert scheduled.weekday() != 6
        assert 4 <= (scheduled - day).days <= 7


@pytest.mark.asyncio
async def test_scheduler_includes_morning_issue_with_diary_and_backup(monkeypatch, bot):
    bot.id = 81
    monkeypatch.setattr(scheduler.news_day, "run", AsyncMock())
    monkeypatch.setattr(scheduler, "BACKGROUND_JOBS_ENABLED", True)
    monkeypatch.setattr(scheduler, "BACKUP_ENABLED", True)
    jobs = scheduler.start_scheduler(bot)
    try:
        assert {job.id for job in jobs.get_jobs()} == {"diary_delivery", "diary_index", "weekly_backup", "news_day"}
        job = jobs.get_job("news_day")
        assert job.args == (bot.id,) and job.max_instances == 1
        assert job.trigger.get_next_fire_time(None, when(1, 5)) == when(1, 6)
        assert job.trigger.get_next_fire_time(None, when(1, 7)) == when(1, 8)
    finally:
        jobs.shutdown(wait=False)
