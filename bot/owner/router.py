"""Узкий маршрут до общих обработчиков Reply и личного разговора."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from .. import config, lisa_lines, request_runtime, session_log, userctx, vault
from ..callbacks import acknowledge
from ..errors import LLMError, LLMFormatError, VaultError
from ..groups.store import Store
from ..middleware import is_private_user_chat
from ..services import private_delivery, waiting_messages
from . import delivery
from .access import profile
from .admin import Admin
from .compose import Unavailable
from .flow import Publisher
from .ledger import safe, track
from .team import person
from .ui import Panels
from .war import input_path, pending_input

log = logging.getLogger(__name__)


def make_router(bot, runtime):
    router = Router(name="owner")
    # Прежние предпросмотры остаются в личке и после отключения бесед.
    store = runtime.store if runtime else Store(bot.id)
    ui = Panels(bot, store)
    publisher = Publisher(ui, runtime) if runtime else None
    admin = Admin(ui, runtime, publisher)
    # Сверять оставшихся получателей можно только после загрузки назначений.
    if publisher and admin.service:
        delivery.recover(runtime, publisher.book)

    sessions = {}
    if admin.service:
        admin.service.invalidate_session = lambda uid: sessions.pop(uid, None)

    def private(event):
        user = event.from_user
        return bool(user and not user.is_bot and is_private_user_chat(event, user.id)
                    and event.bot.id == bot.id and not (runtime and runtime.replaying))

    def authorized(event):
        if not private(event):
            return None
        return actor_for(event.from_user.id)

    def actor_for(uid):
        if uid == ui.owner == config.OWNER_TELEGRAM_ID:
            return admin
        if not admin.service:
            return None
        grant = profile(bot, uid)
        if not grant:
            return None
        if uid not in sessions or sessions[uid][0] != grant.version:
            panel = Panels(bot, store, uid)
            panel.version = grant.version
            writer = Publisher(panel, runtime, publisher.book) if publisher else None
            sessions[uid] = grant.version, Admin(panel, runtime, writer, shared=admin.service)
        return sessions[uid][1]

    async def run(actor, function, *args, failure="Действие не завершено. Проверь «Требуют решения» в /admin."):
        panel = actor.ui
        with userctx.user_scope(panel.owner):
            if userctx.user_root().is_symlink():
                return
            try:
                if not userctx.user_root().exists():
                    vault.ensure_layout()
                if panel.valid():
                    await function(*args)
            except Unavailable as exc:
                await panel.post(str(exc), ("Требуют решения", actor.queue) if runtime else ("Назад", actor.home))
            except LLMError as exc:
                reason = ("Модель дважды вернула ответ неверного формата." if isinstance(exc, LLMFormatError)
                          else "Не удалось получить ответ модели.")
                await panel.post(reason + " Черновик можно открыть в /admin.", ("Требуют решения", actor.queue))
            except (VaultError, OSError):
                if request_runtime.deferring():
                    raise
                await panel.post(failure)
            except Exception as exc:
                log.warning("admin action failed: %s", type(exc).__name__)
                await panel.post(failure)

    @router.message(private_delivery.addressed)
    async def receipt(message: Message):
        await private_delivery.respond(message)

    @router.message(F.chat.type == "private", F.users_shared)
    async def selected(message):
        if private(message) and message.from_user.id == ui.owner and admin.team:
            store.remember_service(ui.owner, message.message_id)
            await run(admin, admin.team.shared, message.users_shared)

    @router.message(F.chat.type == "private", F.text.regexp(r"^/start(?:@\w+)?\s+adm_"))
    async def invitation(message):
        if not admin.team or not message.from_user or message.from_user.is_bot:
            return
        uid = message.from_user.id
        if not is_private_user_chat(message, uid) or uid == ui.owner:
            return
        key = message.text.split("adm_", 1)[1].strip()
        store.remember_service(uid, message.message_id)
        ok = admin.team.directory.claim(key, uid, person(message.from_user))
        if runtime and runtime.replaying:
            return
        if ok:
            await run(admin, admin.team.pending, key)
        await Panels(bot, store, uid).post("Заявка ждёт подтверждения владельца." if ok
                                           else "Приглашение недоступно или уже использовано.")

    async def waiting(actor, message):
        ui = actor.ui
        # Отдельная служебная сессия не меняет активный диалог и не отвечает на /ask.
        if store.is_service(ui.owner, message.message_id):
            return
        sid = f"waiting-{bot.id}-{message.message_id}"
        session_log.append_required(session_id=sid, role="user", kind="waiting",
                                    text=message.text, message_id=message.message_id)
        store.remember_service(ui.owner, message.message_id)
        await request_runtime.after_admission(lambda: finding_for(actor, message, sid))

    async def finding_for(actor, message, sid):
        ui = actor.ui
        try:
            with track(bot, "/waiting", actor.chief):
                finding = await waiting_messages.generate_finding()
        except LLMError as exc:
            await ui.post(exc.lisa_reply)
            return
        if not ui.valid() or (not actor.chief and actor.service.book.epoch):
            return
        text = finding.terminal_text()
        mid = await ui.post(text, poem=True)
        if admin.service:
            safe(admin.service.book.private, ui.owner, mid, "sent", command="/waiting", size=len(text))
            safe(admin.service.book.private, ui.owner, message.message_id, "command", command="/waiting")
        session_log.append_required(session_id=sid, role="assistant", kind="waiting",
                                    text=text, message_id=mid)

    @router.message(F.chat.type == "private", F.content_type == "text", Command("war"))
    async def war_command(message: Message, command):
        actor = authorized(message)
        if not actor or not actor.can("war") or (not actor.chief and actor.service.book.epoch):
            return
        if store.is_service(actor.ui.owner, message.message_id):
            return
        parent = message.reply_to_message
        if actor.war.pending and parent and not command.args and parent.chat.id == actor.ui.owner:
            actor.war.origin = message.message_id
            await run(actor, actor.war.accept, parent, True)
        else:
            await run(actor, actor.war.start, message, command.args)
        store.remember_service(actor.ui.owner, message.message_id)

    @router.message(F.chat.type == "private", F.content_type == "text", Command("send", "admin", "waiting"))
    async def command(message: Message, command):
        actor = authorized(message)
        if not actor:
            return
        panel, writer = actor.ui, actor.publisher
        if actor.war.pending:
            actor.war.reset()
        if command.command == "waiting" and (not actor.can("waiting") or
                (not actor.chief and actor.service.book.epoch)):
            return
        if command.args:
            hint = (lisa_lines.NO_ARGS.format(command="/waiting") if command.command == "waiting"
                    else "Отправь команду без аргументов.")
            await run(actor, panel.post, hint)
        elif command.command == "admin":
            await run(actor, actor.home)
        elif command.command == "waiting":
            await run(actor, waiting, actor, message, failure=lisa_lines.WAITING_FAILED)
        elif not writer:
            await run(actor, panel.post, "Работа с беседами отключена.")
        else:
            parent = message.reply_to_message
            if parent and (parent.chat.id != panel.owner or not parent.from_user or parent.from_user.id != bot.id):
                await run(actor, panel.post, "Ответь командой /send на сообщение Лизы.")
                return
            await run(actor, writer.start, parent.message_id if parent else None)

    @router.callback_query(F.data.startswith("own:"))
    async def callback(query: CallbackQuery):
        actor = authorized(query)
        if not actor or not isinstance(query.message, Message):
            if not runtime or not runtime.replaying:
                await acknowledge(query, "Действие недоступно.")
            return
        action = actor.ui.consume(query)
        if not action:
            await acknowledge(query, "Кнопка устарела. Открой /admin.")
            return
        await acknowledge(query)
        await run(actor, action[1], *action[2:])

    def expects_input(message: Message):
        parent = message.reply_to_message
        if not parent or parent.chat.id != message.chat.id:
            return False
        actor = authorized(message)
        return bool(actor and (parent.message_id in actor.inputs or
                    (actor.publisher and parent.message_id in actor.publisher.edits)))

    @router.message(expects_input)
    async def correction(message: Message):
        actor = authorized(message)
        if not actor:
            return
        mid = message.reply_to_message.message_id
        store.remember_service(actor.ui.owner, message.message_id)
        if mid in actor.inputs:
            return await run(actor, actor.save_input, actor.inputs.pop(mid), message.text or "")
        if (message.content_type != "text" or not message.text.strip()
                or message.text.strip().startswith("/")):
            await run(actor, actor.ui.post, "Пришли непустой текст ответом на запрос правки.")
            return
        edit = actor.publisher.edits.pop(mid)
        await run(actor, actor.publisher.act, *edit, message.text)

    def war_input(message: Message):
        if message.chat.type != "private" or not (message.text or message.forward_origin):
            return False
        if not message.from_user or not is_private_user_chat(message, message.from_user.id):
            return False
        if not message.forward_origin and message.text.lstrip().startswith("/"):
            return False
        uid = message.chat.id
        if store.is_service(uid, message.message_id):
            return True
        state = pending_input(bot.id, uid)
        # Ожидание решения относится к одному тексту. Новые реплики проходят дальше.
        return bool(state and (not state["material"] or state["origin"] == message.message_id))

    @router.message(war_input)
    async def news(message: Message):
        uid = message.chat.id
        if store.is_service(uid, message.message_id):
            return
        actor = authorized(message)
        if not actor or not actor.war.pending or actor.ui.version != actor.war.saved_version:
            from ..atomic import atomic_write_json
            atomic_write_json(input_path(bot.id, uid), {})
            if actor:
                actor.war.reset()
            store.remember_service(uid, message.message_id)
            await Panels(bot, store, uid).post("Права изменились. Старое приглашение /war закрыто.")
            return
        await run(actor, actor.war.receive, message)

    async def review_input(uid, state):
        actor = actor_for(uid)
        if actor:
            # Во время простоя вход мог быть записан уже после создания панели.
            from .war import WarMenu
            actor.war = WarMenu(actor.ui, actor.publisher)
            if actor.publisher:
                actor.publisher.war = actor.war
            try:
                actor.war.check(actor.war.pending)
            except Unavailable:
                pass
            else:
                await run(actor, actor.war.clarify)
                return
        from ..atomic import atomic_write_json
        atomic_write_json(input_path(bot.id, uid), {})
        if actor:
            actor.war.reset()
        await Panels(bot, store, uid).post("Доступ к /war или адресат изменился. Старый выбор закрыт.")

    if admin.service:
        admin.service.review_input = review_input

    def service_reply(message: Message):
        parent = message.reply_to_message
        return bool(parent and message.chat.type == "private"
                    and store.is_service(message.chat.id, parent.message_id))

    @router.message(service_reply)
    async def isolate(message: Message):
        # Просроченная правка и ответы на неё также остаются служебными.
        store.remember_service(message.chat.id, message.message_id)

    return router
