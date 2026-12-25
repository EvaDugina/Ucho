"""Воскресные наблюдения, реплики «Миниатюра» и резервные копии."""
import logging
from datetime import datetime, timedelta

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from . import backup
from .config import (
    BACKGROUND_JOBS_ENABLED,
    BACKUP_ENABLED,
    BACKUP_HOUR,
    BACKUP_KEEP,
    BACKUP_PATH,
    BACKUP_WEEKDAY,
    DAILY_TZ,
    VAULT_PATH,
)
from .diary import MOSCOW
from .services.diary_delivery import backfill, dispatch

log = logging.getLogger(__name__)


def start_scheduler(bot: Bot, *, groups=None) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=MOSCOW)
    if groups is not None:
        # Запускать в основном цикле aiogram. Сетевые вызовы идут в задачах бесед.
        async def service_groups():
            groups.tick()

        scheduler.add_job(service_groups, "interval", seconds=1, id="groups", coalesce=True)
    if BACKGROUND_JOBS_ENABLED:
        # Проверка четверть часа также повторяет неудачный анализ в день рассылки.
        scheduler.add_job(dispatch, CronTrigger(minute="*/15", timezone=MOSCOW), args=[bot],
                          next_run_time=datetime.now(MOSCOW), id="diary_delivery", coalesce=True)
        scheduler.add_job(backfill, "interval", seconds=60, id="diary_index",
                          next_run_time=datetime.now(MOSCOW) + timedelta(seconds=1), coalesce=True)
    if BACKUP_ENABLED:
        scheduler.add_job(
            _make_backup, CronTrigger(day_of_week=BACKUP_WEEKDAY, hour=BACKUP_HOUR, minute=0, timezone=DAILY_TZ),
            id="weekly_backup",
        )
    scheduler.start()
    return scheduler


async def _make_backup() -> None:
    try:
        if backup.has_backup_this_week(BACKUP_PATH, tz_name=DAILY_TZ):
            return
        result = backup.create_backup(VAULT_PATH, BACKUP_PATH, keep=BACKUP_KEEP)
        log.info("backup complete path=%s files=%s bytes=%s", result.path, result.files, result.bytes)
    except Exception:
        backup.last_failed[BACKUP_PATH.resolve()] = datetime.now().timestamp()
        log.exception("weekly backup failed")
