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
from .owner.ledger import office, safe
from .services import news_day

log = logging.getLogger(__name__)


def start_scheduler(bot: Bot, *, groups=None) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=MOSCOW)
    # Общая задача для запуска, четырёхчасового сбора и утреннего отбора.
    scheduler.add_job(news_day.run, CronTrigger(hour="0,4,6,8,12,16,20", timezone=MOSCOW),
                      args=[bot.id], next_run_time=datetime.now(MOSCOW), id="news_day",
                      coalesce=True, max_instances=1, misfire_grace_time=None)
    service = office(bot)
    if service:
        async def admin_tick():
            service.start_tasks()
        scheduler.add_job(admin_tick, "interval", seconds=1, id="admin", coalesce=True)
    if groups is not None:
        # Запускать в основном цикле aiogram. Сетевые вызовы идут в задачах бесед.
        async def service_groups():
            groups.tick()

        scheduler.add_job(service_groups, "interval", seconds=1, id="groups", coalesce=True)
    if BACKGROUND_JOBS_ENABLED:
        from .services.diary_delivery import backfill, dispatch

        # Проверка четверть часа также повторяет неудачный анализ в день рассылки.
        scheduler.add_job(dispatch, CronTrigger(minute="*/15", timezone=MOSCOW), args=[bot],
                          next_run_time=datetime.now(MOSCOW), id="diary_delivery", coalesce=True)
        scheduler.add_job(backfill, "interval", seconds=60, id="diary_index",
                          next_run_time=datetime.now(MOSCOW) + timedelta(seconds=1), coalesce=True)
    if BACKUP_ENABLED:
        scheduler.add_job(
            _make_backup, CronTrigger(day_of_week=BACKUP_WEEKDAY, hour=BACKUP_HOUR, minute=0, timezone=DAILY_TZ),
            id="weekly_backup", kwargs={"service": service},
        )
    scheduler.start()
    return scheduler


async def _make_backup(*, manual=False, service=None) -> bool:
    if not manual and service and service.copying:
        return False
    try:
        result = await backup.create_backup_async(VAULT_PATH, BACKUP_PATH, keep=BACKUP_KEEP,
                                                  weekly=None if manual else DAILY_TZ)
        if not result:
            return True
        log.info("backup complete path=%s files=%s bytes=%s", result.path, result.files, result.bytes)
        return True
    except Exception:
        backup.last_failed[BACKUP_PATH.resolve()] = datetime.now().timestamp()
        log.exception("weekly backup failed")
        if service:
            safe(service.issue, "backup")
        return False
