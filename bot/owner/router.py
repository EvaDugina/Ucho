"""Узкий маршрут до общих обработчиков Reply и личного разговора."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from .. import config, session_log, userctx
from ..errors import LLMError, LLMFormatError
from ..groups.store import Store
from ..middleware import is_private_user_chat
from ..services import waiting_messages
from .admin import Admin
from .compose import Unavailable
from .flow import Publisher
from .ledger import safe, track
from .ui import Panels

log = logging.getLogger(__name__)


def make_router(bot, runtime):
    router = Router(name="owner")
    # Прежние предпросмотры остаются в личке и после отключения бесед.
    store = runtime.store if runtime else Store(bot.id)
    ui = Panels(bot, store)
    publisher = Publisher(ui, runtime) if runtime else None
    admin = Admin(ui, runtime, publisher)

    def authorized(event):
        user = event.from_user
        return bool(user and not user.is_bot and user.id == ui.owner == config.OWNER_TELEGRAM_ID
                    and is_private_user_chat(event, user.id) and event.bot.id == bot.id
                    and not (runtime and runtime.replaying))

    async def run(function, *args, failure="Действие не завершено. Проверь «Требуют решения» в /admin."):
        with userctx.user_scope(ui.owner):
            if userctx.user_root().is_symlink():
                return
            try:
                await function(*args)
            except Unavailable as exc:
                await ui.post(str(exc), ("Требуют решения", admin.queue) if runtime else ("Назад", admin.home))
            except LLMError as exc:
                reason = ("Модель дважды вернула ответ неверного формата." if isinstance(exc, LLMFormatError)
                          else "Не удалось получить ответ модели.")
                await ui.post(reason + " Черновик можно открыть в /admin.", ("Требуют решения", admin.queue))
            except Exception as exc:
                # В исключении транспорта может находиться отправляемый текст.
                log.warning("owner action failed: %s", type(exc).__name__)
                await ui.post(failure)

    async def waiting(message):
        # Отдельная служебная сессия не меняет активный диалог и не отвечает на /ask.
        if store.is_service(ui.owner, message.message_id):
            return
        sid = f"waiting-{bot.id}-{message.message_id}"
        session_log.append_required(session_id=sid, role="user", kind="waiting",
                                    text=message.text, message_id=message.message_id)
        store.remember_service(ui.owner, message.message_id)
        try:
            with track(bot, "/waiting", True):
                finding = await waiting_messages.generate_finding()
        except LLMError as exc:
            await ui.post(exc.user_message)
            return
        text = finding.terminal_text()
        mid = await ui.post(text, poem=True)
        if admin.service:
            safe(admin.service.book.private, ui.owner, mid, "sent", command="/waiting", size=len(text))
            safe(admin.service.book.private, ui.owner, message.message_id, "command", command="/waiting")
        session_log.append_required(session_id=sid, role="assistant", kind="waiting",
                                    text=text, message_id=mid)

    @router.message(F.chat.type == "private", F.content_type == "text", Command("send", "admin", "waiting"))
    async def command(message: Message, command):
        if not authorized(message):
            return
        if command.args:
            await run(ui.post, "Отправь команду без аргументов.")
        elif command.command == "admin":
            await run(admin.home)
        elif command.command == "waiting":
            await run(waiting, message, failure="Не удалось завершить /waiting. Попробуй ещё раз.")
        elif not publisher:
            await run(ui.post, "Работа с беседами отключена.")
        else:
            parent = message.reply_to_message
            if parent and (parent.chat.id != ui.owner or not parent.from_user or parent.from_user.id != bot.id):
                await run(ui.post, "Ответь командой /send на сообщение Лизы.")
                return
            await run(publisher.start, parent.message_id if parent else None)

    @router.callback_query(F.data.startswith("own:"))
    async def callback(query: CallbackQuery):
        if not authorized(query) or not isinstance(query.message, Message):
            if not runtime or not runtime.replaying:
                await query.answer("Действие недоступно.")
            return
        action = ui.consume(query)
        if not action:
            await query.answer("Кнопка устарела. Открой /admin.")
            return
        await query.answer()
        await run(action[1], *action[2:])

    def is_edit(message: Message):
        parent = message.reply_to_message
        return bool(publisher and parent and parent.chat.id == ui.owner
                    and parent.message_id in publisher.edits and authorized(message))

    @router.message(is_edit)
    async def correction(message: Message):
        store.remember_service(ui.owner, message.message_id)
        if (message.content_type != "text" or not message.text.strip()
                or message.text.strip().startswith("/")):
            await run(ui.post, "Пришли непустой текст ответом на запрос правки.")
            return
        edit = publisher.edits.pop(message.reply_to_message.message_id)
        await run(publisher.act, *edit, message.text)

    @router.message(lambda m: bool(m.reply_to_message and authorized(m)
                                   and m.reply_to_message.message_id in admin.inputs))
    async def setting(message: Message):
        store.remember_service(ui.owner, message.message_id)
        kind = admin.inputs.pop(message.reply_to_message.message_id)
        await run(admin.save_input, kind, message.text or "")

    def service_reply(message: Message):
        parent = message.reply_to_message
        return bool(parent and message.chat.type == "private"
                    and store.is_service(message.chat.id, parent.message_id))

    @router.message(service_reply)
    async def isolate(message: Message):
        # Просроченная правка и ответы на неё также остаются служебными.
        store.remember_service(message.chat.id, message.message_id)

    return router
