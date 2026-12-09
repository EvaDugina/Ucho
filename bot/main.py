import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import ErrorEvent

from . import backup, llm, recovery, session, session_log, userctx, users, vault
from .commands import set_chat_commands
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
from .middleware import AccessMiddleware
from .scheduler import start_scheduler

configure_logging(LOG_LEVEL)
log = logging.getLogger("ucho.main")


async def _setup_commands(bot: Bot) -> None:
    """Установить меню в личном чате владельца."""
    try:
        await bot.delete_my_commands()  # для всех остальных — пусто
        for uid in users.allowed_ids():
            try:
                await set_chat_commands(bot, uid, owner=users.is_owner(uid))
            except Exception:
                log.exception("failed to set commands for uid=%s", uid)
        log.info("bot commands registered for %d allowed user(s)", len(users.allowed_ids()))
    except Exception:
        log.exception("failed to set bot commands")


async def _send_billing_alert(bot: Bot) -> None:
    await bot.send_message(OWNER_TELEGRAM_ID, BILLING_MESSAGE)


async def main() -> None:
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
    restored = session.restore_all(only_uid=OWNER_TELEGRAM_ID)
    pending_uids = [
        uid for uid, s in restored if users.is_allowed(uid) and session.has_pending(s)
    ]
    queued_uids = [
        uid for uid, s in restored if users.is_allowed(uid) and session.has_queued(s)
    ]
    for uid in pending_uids:
        log.info("pending_answer detected for uid=%s — recovery will run after startup", uid)
    for uid in queued_uids:
        log.info("queued_answer detected for uid=%s — recovery will run after pending", uid)

    if TELEGRAM_PROXY_URL:
        log.info("telegram proxy enabled via TELEGRAM_PROXY_URL")
        bot = Bot(token=TELEGRAM_BOT_TOKEN, session=AiohttpSession(proxy=TELEGRAM_PROXY_URL))
    else:
        bot = Bot(token=TELEGRAM_BOT_TOKEN)
    llm.set_billing_notifier(lambda: _send_billing_alert(bot))
    dp = Dispatcher()
    dp.message.middleware(AccessMiddleware())
    dp.callback_query.middleware(AccessMiddleware())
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

    # Завершаем сохранённые записи до обработки очереди Telegram.
    if STARTUP_RECOVERY_ENABLED:
        for uid in pending_uids:
            try:
                await recovery.process_pending_on_startup(bot, uid)
            except Exception:
                log.exception("pending recovery failed for uid=%s", uid)

        # Durable merge-slot сообщений, пришедших во время прошлой генерации, дожимаем
        # после pending recovery: он не должен обгонять уже взятый в LLM ответ.
        for uid in queued_uids:
            try:
                await recovery.process_queued_on_startup(bot, uid)
            except Exception:
                log.exception("queued recovery failed for uid=%s", uid)

        # Восстанавливаем сообщения по порядку с исходными датами.
        try:
            await recovery.process_offline_backlog(bot, dp)
        except Exception:
            log.exception("offline backlog processing failed")
    else:
        log.info("startup recovery disabled by config")

    scheduler = start_scheduler(bot) if BACKGROUND_JOBS_ENABLED or BACKUP_ENABLED else None
    log.info("bot starting polling…")
    try:
        await dp.start_polling(bot)
    finally:
        llm.set_billing_notifier(None)
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
