import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
async def test_scheduler_has_only_diary_jobs_and_backup(monkeypatch, bot):
    monkeypatch.setattr(scheduler, "BACKGROUND_JOBS_ENABLED", True)
    monkeypatch.setattr(scheduler, "BACKUP_ENABLED", True)
    jobs = scheduler.start_scheduler(bot)
    try:
        assert {job.id for job in jobs.get_jobs()} == {"diary_delivery", "diary_index", "weekly_backup"}
    finally:
        jobs.shutdown(wait=False)
