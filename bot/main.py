import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import ErrorEvent

from . import backup, llm, recovery, request_runtime, session, session_log, userctx, vault
from .commands import set_owner_commands
from .config import (
    BACKGROUND_JOBS_ENABLED,
    BACKUP_ENABLED,
    BACKUP_KEEP,
    BACKUP_PATH,
    DAILY_TZ,
    LOG_LEVEL,
    OWNER_TELEGRAM_ID,
    STARTUP_RECOVERY_ENABLED,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_PROXY_URL,
    VAULT_PATH,
)
from .errors import BILLING_MESSAGE
from .handlers import router
from .logging_setup import configure_logging
from .scheduler import start_scheduler
from .services import waiting_messages
from .voice_config import published

log = logging.getLogger("ucho.main")


async def _setup_commands(bot: Bot) -> None:
    """Установить меню в личном чате владельца."""
    try:
        await bot.delete_my_commands()  # для всех остальных — пусто
        await set_owner_commands(bot)
    except Exception:
        log.exception("failed to set bot commands")


async def _send_billing_alert(bot: Bot) -> None:
    await bot.send_message(OWNER_TELEGRAM_ID, BILLING_MESSAGE)


def create_bot() -> Bot:
    return Bot(token=TELEGRAM_BOT_TOKEN, session=AiohttpSession(proxy=TELEGRAM_PROXY_URL or None))


async def main() -> None:
    async with create_bot() as bot:
        await run_bot(bot)


async def run_bot(bot: Bot) -> None:
    configure_logging(LOG_LEVEL)
    published()
    # Контекст владельца + структура его данных (на случай свежего вольта).
    userctx.set_user(OWNER_TELEGRAM_ID)
    vault.ensure_layout()
    session_log.rebuild_views()
    if BACKUP_ENABLED:
        removed = backup.prune_backups(BACKUP_PATH, keep=BACKUP_KEEP)
        if removed:
            log.info("old backups removed: %s", removed)
        if not backup.has_backup_this_week(BACKUP_PATH, tz_name=DAILY_TZ):
            result = backup.create_backup(VAULT_PATH, BACKUP_PATH, keep=BACKUP_KEEP)
            log.info("startup backup complete path=%s files=%s", result.path, result.files)

    # Учитываем только незавершённую работу в дневнике владельца.
    session.restore_all(only_uid=OWNER_TELEGRAM_ID)
    recovery.migrate_queued()
    await waiting_messages.cleanup(bot, OWNER_TELEGRAM_ID)
    try:
        waiting_messages.phrases()
    except Exception:
        log.exception('waiting phrases unavailable')

    llm.set_billing_notifier(lambda: _send_billing_alert(bot))
    dp = Dispatcher()
    dp.include_router(router)

    @dp.errors()
    async def _on_error(event: ErrorEvent) -> bool:
        # Глобальная сеть безопасности: что не поймал локальный try/except в
        # хэндлере — логируем здесь (трейс в stderr + .ucho/log.md через
        # logging), наружу пользователю трейс НЕ выпускаем. Возвращаем True —
        # помечаем апдейт обработанным, чтобы aiogram не дублировал трейс.
        log.error("unhandled error on update: %r", event.exception, exc_info=event.exception)
        return True

    await _setup_commands(bot)
    if not BACKGROUND_JOBS_ENABLED:
        log.info("background jobs disabled by config")

    # Новые входящие updates заменяют прежний pending до его восстановления.
    if STARTUP_RECOVERY_ENABLED:
        await recovery.process_offline_backlog(bot, dp)
        current = session.get()
        if current and session.has_pending(current) and request_runtime.can_recover(
            bot.id, current.pending_answer_event_id,
        ):
            state = request_runtime.load_state()
            record = request_runtime.bot_state(state, bot.id)
            latest = record["latest"]
            if not latest:
                record["latest"] = {
                    "id": f"recovery:{current.pending_answer_event_id}", "status": "running",
                    "raw_event_id": current.pending_answer_event_id, "session_id": current.id,
                }
                request_runtime.save_state(state)
            with request_runtime.defer():
                await request_runtime.run(
                    bot, OWNER_TELEGRAM_ID, record["latest"]["id"],
                    lambda: recovery.process_pending_on_startup(bot, OWNER_TELEGRAM_ID), resume=True,
                )
    else:
        log.info("startup recovery disabled by config")
    scheduler = start_scheduler(bot) if BACKGROUND_JOBS_ENABLED or BACKUP_ENABLED else None
    log.info("bot starting polling…")
    try:
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        await request_runtime.shutdown()
        llm.set_billing_notifier(None)
        if scheduler is not None:
            scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
