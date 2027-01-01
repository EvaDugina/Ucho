import asyncio
import logging
import socket
import sys
from contextlib import AsyncExitStack

from aiogram import Bot

from . import backup, llm, recovery, request_runtime, session_log, userctx, vault
from .apple_telegram import router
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
from .errors import BILLING_ALERT
from .groups.router import make_router
from .groups.runtime import Runtime
from .intake import DurableDispatcher
from .logging_setup import configure_logging
from .owner.ledger import office, safe
from .owner.router import make_router as owner_router
from .owner.ui import cleanup_panels
from .scheduler import start_scheduler
from .services import dialogue_pause, private_reply, waiting_messages
from .services.apples import validate_prompts
from .telegram_session import TelegramSession

log = logging.getLogger("ucho.main")


async def _send_billing_alert(bot: Bot) -> None:
    if office(bot):
        await office(bot).ui.post(BILLING_ALERT)
    else:
        await bot.send_message(OWNER_TELEGRAM_ID, BILLING_ALERT)


def create_bot() -> Bot:
    return Bot(token=TELEGRAM_BOT_TOKEN, session=TelegramSession(proxy=TELEGRAM_PROXY_URL or None))


async def main(*, reserve=False) -> None:
    async with create_bot() as bot:
        await run_bot(bot, reserve=reserve)


async def run_bot(bot: Bot, *, reserve=False) -> None:
    configure_logging(LOG_LEVEL)
    validate_prompts()
    # Контекст владельца + структура его данных (на случай свежего вольта).
    userctx.set_user(OWNER_TELEGRAM_ID)
    vault.ensure_layout()
    session_log.rebuild_views()
    backup_failed = False
    if BACKUP_ENABLED:
        try:
            removed = await asyncio.to_thread(backup.prune_backups, BACKUP_PATH, keep=BACKUP_KEEP)
            if removed:
                log.info("old backups removed: %s", removed)
            result = await backup.create_backup_async(VAULT_PATH, BACKUP_PATH, keep=BACKUP_KEEP, weekly=DAILY_TZ)
            if result:
                log.info("startup backup complete path=%s files=%s", result.path, result.files)
        except (OSError, ValueError, RuntimeError):
            log.exception("startup backup failed")
            backup_failed = True

    await waiting_messages.cleanup(bot, OWNER_TELEGRAM_ID)
    await cleanup_panels(bot)
    try:
        waiting_messages.catalog()
    except Exception:
        log.exception('waiting phrases unavailable')

    llm.set_billing_notifier(lambda: _send_billing_alert(bot))
    dp = DurableDispatcher()
    groups = Runtime(bot) if GROUPS_ENABLED else None
    dp.include_router(owner_router(bot, groups))
    if reserve:
        service = office(bot)
        if (not service or (groups and (groups.admin_unavailable or groups.blocked))
                or (service.publisher and service.publisher.book.unavailable)):
            raise RuntimeError("Резерв не может подтвердить обслуживание")
        await service.enter_reserve(socket.gethostname())
        log.info("reserve ready maintenance=%s", service.emergency)
    dialogue_pause.restore_owner(bot, OWNER_TELEGRAM_ID)
    if backup_failed and office(bot):
        safe(office(bot).issue, "backup")
    if groups:
        dp.include_router(make_router(groups))
    dp.include_router(router)

    await setup_commands(bot)
    if not BACKGROUND_JOBS_ENABLED:
        log.info("legacy diary jobs disabled by config")

    # Новые входящие updates заменяют прежний pending до его восстановления.
    if STARTUP_RECOVERY_ENABLED:
        while not await recovery.process_offline_backlog(
            bot, dp, allowed_updates=dp.resolve_used_update_types(),
        ):
            # Не публиковать отложенную реплику до разбора отзывов и выхода из чата.
            await asyncio.sleep(5)
        userctx.set_user(OWNER_TELEGRAM_ID)
        if not dialogue_pause.paused(bot.id, OWNER_TELEGRAM_ID):
            try:
                with request_runtime.defer():
                    await private_reply.resume_owner(bot)
            except dialogue_pause.STATE_ERRORS:
                dialogue_pause.hold(bot, OWNER_TELEGRAM_ID)
    else:
        log.info("startup recovery disabled by config")
    if groups:
        groups.replaying = False
        groups.tick()
        if panel := getattr(office(bot), "channel_panel", None):
            await panel.resume()
    if office(bot):
        office(bot).active = True
        office(bot).start_tasks()
    scheduler = start_scheduler(bot, groups=groups)
    log.info("bot starting polling…")
    try:
        async with AsyncExitStack() as stack:
            if groups and not reserve:
                from .groups.reoffer import local_requests

                await stack.enter_async_context(local_requests(groups))
            await dp.start_polling(bot, close_bot_session=False, handle_as_tasks=False)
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
    asyncio.run(main(reserve=sys.argv[1:] == ["--reserve"]))
