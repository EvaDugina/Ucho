import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import ErrorEvent

from . import backup, llm, recovery, request_runtime, session, session_log, userctx, vault
from .apple_telegram import restore_entry, restore_reaction, router
from .commands import setup_commands
from .config import (
    BACKGROUND_JOBS_ENABLED,
    BACKUP_ENABLED,
    BACKUP_KEEP,
    BACKUP_PATH,
    DAILY_TZ,
    GROUPS_ENABLED,
    LOG_LEVEL,
    OWNER_TELEGRAM_ID,
    STARTUP_RECOVERY_ENABLED,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_PROXY_URL,
    VAULT_PATH,
)
from .errors import BILLING_MESSAGE
from .groups.router import make_router
from .groups.runtime import Runtime
from .logging_setup import configure_logging
from .owner.ledger import office, safe
from .owner.router import make_router as owner_router
from .scheduler import start_scheduler
from .services import waiting_messages
from .services.apples import validate_prompts
from .telegram_session import TelegramSession

log = logging.getLogger("ucho.main")


async def _send_billing_alert(bot: Bot) -> None:
    if office(bot):
        await office(bot).ui.post(BILLING_MESSAGE)
    else:
        await bot.send_message(OWNER_TELEGRAM_ID, BILLING_MESSAGE)


def create_bot() -> Bot:
    return Bot(token=TELEGRAM_BOT_TOKEN, session=TelegramSession(proxy=TELEGRAM_PROXY_URL or None))


async def main() -> None:
    async with create_bot() as bot:
        await run_bot(bot)


async def run_bot(bot: Bot) -> None:
    configure_logging(LOG_LEVEL)
    validate_prompts()
    # Контекст владельца + структура его данных (на случай свежего вольта).
    userctx.set_user(OWNER_TELEGRAM_ID)
    vault.ensure_layout()
    session_log.rebuild_views()
    backup_failed = False
    if BACKUP_ENABLED:
        try:
            removed = backup.prune_backups(BACKUP_PATH, keep=BACKUP_KEEP)
            if removed:
                log.info("old backups removed: %s", removed)
            if not backup.has_backup_this_week(BACKUP_PATH, tz_name=DAILY_TZ):
                result = backup.create_backup(VAULT_PATH, BACKUP_PATH, keep=BACKUP_KEEP)
                log.info("startup backup complete path=%s files=%s", result.path, result.files)
        except (OSError, ValueError, RuntimeError):
            log.exception("startup backup failed")
            backup_failed = True

    # Учитываем только незавершённую работу в дневнике владельца.
    session.restore_all(only_uid=OWNER_TELEGRAM_ID, restore_voice=False)
    recovery.migrate_queued()
    await waiting_messages.cleanup(bot, OWNER_TELEGRAM_ID)
    try:
        waiting_messages.catalog()
    except Exception:
        log.exception('waiting phrases unavailable')

    llm.set_billing_notifier(lambda: _send_billing_alert(bot))
    dp = Dispatcher()
    groups = Runtime(bot) if GROUPS_ENABLED else None
    dp.include_router(owner_router(bot, groups))
    if backup_failed and office(bot):
        safe(office(bot).issue, "backup")
    if groups:
        dp.include_router(make_router(groups))
    dp.include_router(router)

    @dp.errors()
    async def _on_error(event: ErrorEvent) -> bool:
        # Глобальная сеть безопасности: что не поймал локальный try/except в
        # хэндлере — логируем здесь (трейс в stderr + .ucho/log.md через
        # logging), наружу пользователю трейс НЕ выпускаем. Возвращаем True —
        # помечаем апдейт обработанным, чтобы aiogram не дублировал трейс.
        log.error("unhandled error on update: %r", event.exception, exc_info=event.exception)
        return True

    await setup_commands(bot)
    if not BACKGROUND_JOBS_ENABLED:
        log.info("legacy diary jobs disabled by config")

    # Новые входящие updates заменяют прежний pending до его восстановления.
    if STARTUP_RECOVERY_ENABLED:
        while not await recovery.process_offline_backlog(
            bot, dp, allowed_updates=dp.resolve_used_update_types(),
        ):
            if not groups:
                break
            # Не публиковать отложенную реплику до разбора отзывов и выхода из чата.
            await asyncio.sleep(5)
        userctx.set_user(OWNER_TELEGRAM_ID)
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
                    lambda: restore_reaction(bot), resume=True,
                )
        else:
            with request_runtime.defer():
                await restore_entry(bot)
    else:
        log.info("startup recovery disabled by config")
    if groups:
        groups.replaying = False
        groups.tick()
    if office(bot):
        office(bot).active = True
        office(bot).start_tasks()
    scheduler = start_scheduler(bot, groups=groups)
    log.info("bot starting polling…")
    try:
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        if office(bot):
            await office(bot).close()
        if groups:
            groups.replaying = True
            await groups.shutdown()
        await request_runtime.shutdown()
        llm.set_billing_notifier(None)
        if scheduler is not None:
            scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
