"""Узкий маршрут до общих обработчиков Reply и личного разговора."""
from __future__ import annotations

import logging
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, Update

from .. import config, lisa_lines, lisa_mode, request_runtime, userctx, vault
from ..callbacks import acknowledge, remove_buttons, remove_stale
from ..errors import LLMError, LLMFormatError, VaultError
from ..groups import channel_history, channels
from ..groups.store import Store
from ..middleware import is_private_user_chat
from ..services import dialogue_pause, private_delivery
from . import delivery, message_links, waiting
from .access import profile
from .admin import Admin
from .compose import Unavailable
from .flow import Publisher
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

    async def run(actor, function, *args, failure="Действие не завершено. Проверь «Требуют решения» в /admin.", **kwargs):
        panel = actor.ui
        with userctx.user_scope(panel.owner):
            if userctx.user_root().is_symlink():
                return
            try:
                if not userctx.user_root().exists():
                    vault.ensure_layout()
                if panel.valid():
                    await function(*args, **kwargs)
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

    @router.message(F.chat.type == "private", F.chat_shared)
    async def selected_channel(message: Message):
        if (admin.channels and authorized(message) is admin
                and not dialogue_pause.paused(bot.id, ui.owner)):
            store.remember_service(ui.owner, message.message_id)
            await run(admin, admin.channels.shared, message.chat_shared)

    @router.channel_post(F.chat.type == "channel")
    @router.edited_channel_post(F.chat.type == "channel")
    async def channel_post(message: Message, event_update: Update):
        if not runtime:
            return
        channel = await channels.discover(runtime, message.chat)
        if not channel:
            return
        if channel.stage == "pending":
            if not runtime.replaying and not channel.notified:
                await run(admin, admin.channels.notify, channel)
            return
        async with runtime.locks[channel.chat]:
            if runtime.channels.get(channel.chat) is channel:
                channel_history.receive(store, channel, message, event_update.update_id,
                                        edited=event_update.edited_channel_post is not None)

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

    async def review_waiting(uid):
        if actor := actor_for(uid):
            await waiting.review(actor)

    @router.my_chat_member(F.chat.type == "channel")
    async def channel_membership(event: ChatMemberUpdated, event_update: Update):
        if runtime and event.new_chat_member.user.id == bot.id:
            channel = await channels.membership(runtime, event, event_update.update_id)
            if channel and not runtime.replaying:
                await run(admin, admin.channels.notify, channel)

    async def mode_menu(version=None, enabled=None):
        if version is not None and not lisa_mode.change(enabled, version):
            await ui.post("Режим уже изменился. Показываю текущую настройку.")
        active, version = lisa_mode.state()
        label = "Выключить военное положение" if active else "Включить военное положение"
        await ui.post("Режим Лизы · " + lisa_mode.label(active) +
                      "\nОдин режим для личных диалогов, групп и рассылок."
                      "\nЛиза начинает каждый новый ответ, вариант и правку в текущем режиме."
                      "\nНачатые и готовые тексты сохраняются.\nНовости — /news.",
                      (label, mode_menu, version, not active))

    @router.message(F.chat.type == "private", F.content_type == "text", Command("war"))
    async def war_command(message: Message):
        if authorized(message) is not admin or store.is_service(ui.owner, message.message_id):
            return
        await run(admin, mode_menu)
        store.remember_service(ui.owner, message.message_id)

    @router.message(F.chat.type == "private", F.content_type == "text", Command("news"))
    async def news_command(message: Message, command):
        actor = authorized(message)
        if actor is not admin:
            return
        if store.is_service(actor.ui.owner, message.message_id):
            return

        async def open_news():
            await actor.war.pages.close()
            parent = message.reply_to_message
            if actor.war.pending and actor.war.material:
                await actor.war.clarify()
            elif actor.war.pending and parent and not command.args and parent.chat.id == actor.ui.owner:
                actor.war.origin = message.message_id
                await actor.war.accept(parent, True)
            else:
                await actor.war.start(message, command.args)

        await run(actor, open_news)
        store.remember_service(actor.ui.owner, message.message_id)

    @router.callback_query(F.data.startswith("news:"))
    async def news_choice(query: CallbackQuery):
        if authorized(query) is not admin or not isinstance(query.message, Message):
            if not runtime or not runtime.replaying:
                await acknowledge(query, "Действие недоступно.")
            return
        if dialogue_pause.paused(bot.id, ui.owner):
            return await acknowledge(query, "Диалог приостановлен. Открой /admin.")
        await acknowledge(query)
        await run(admin, admin.war.browse, query)

    @router.message(F.chat.type == "private", F.content_type == "text", Command("send", "admin", "waiting"))
    async def command(message: Message, command):
        actor = authorized(message)
        if not actor:
            return
        panel, writer = actor.ui, actor.publisher
        if writer:
            writer.clear_link_input()
        if actor.chief and dialogue_pause.paused(bot.id, panel.owner):
            if command.command == "admin":
                await run(actor, actor.review_dialogue, panel.owner)
            return
        # Панель, черновик и /waiting не отменяют уже принятый материал /news.
        if command.command == "waiting" and (not actor.can("waiting") or
                (not actor.chief and actor.service.book.epoch)):
            return
        if (actor is admin and admin.channels and command.command == "admin" and command.args
                and re.fullmatch(r"@[a-zA-Z0-9_]{1,32}|-[0-9]{1,16}", command.args)):
            await admin.channels.cancel_pick()
            address = command.args
            await run(actor, admin.channels.find, int(address) if address.startswith("-") else address)
        elif command.args:
            hint = (lisa_lines.NO_ARGS.format(command="/waiting") if command.command == "waiting"
                    else "Отправь команду без аргументов.")
            await run(actor, panel.post, hint)
        elif command.command == "admin":
            await run(actor, actor.home)
        elif command.command == "waiting":
            await run(actor, waiting.accept, actor, message, failure=lisa_lines.WAITING_FAILED)
        elif not writer:
            await run(actor, panel.post, "Работа с беседами отключена.")
        else:
            parent = message.reply_to_message
            if parent and (parent.chat.id != panel.owner or not parent.from_user or parent.from_user.id != bot.id):
                await run(actor, panel.post, "Ответь командой /send на сообщение Лизы.")
                return
            await run(actor, writer.start, parent.message_id if parent else None)

    @router.callback_query(F.data.startswith("pick:"))
    async def pick(query: CallbackQuery):
        actor = authorized(query)
        if not actor or not actor.publisher or not isinstance(query.message, Message):
            if not runtime or not runtime.replaying:
                await acknowledge(query, "Действие недоступно.")
            return
        if dialogue_pause.paused(bot.id, actor.ui.owner):
            return await acknowledge(query, "Диалог приостановлен.")
        await acknowledge(query)
        await run(actor, actor.publisher.selection_click, query)

    @router.callback_query(F.data.startswith("own:"))
    async def callback(query: CallbackQuery):
        actor = authorized(query)
        if not actor or not isinstance(query.message, Message):
            if not runtime or not runtime.replaying:
                await acknowledge(query, "Действие недоступно.")
                if private(query):
                    await remove_stale(query)
            return
        mid = query.message.message_id
        action = actor.ui.action(query)
        if not action:
            await acknowledge(query, "Кнопка устарела. Открой /admin.")
            if query.message.message_id not in actor.ui.screens:
                await remove_stale(query)
            return
        if dialogue_pause.paused(bot.id, actor.ui.owner):
            # При повреждении владельцу нужен доступ к сверке. Префикс own:
            # сам по себе не даёт разрешения на генерацию или публикацию.
            if not actor.chief or action[1] not in (actor.review_dialogue, actor.queue, actor.home):
                actor.ui.forget(mid)
                await acknowledge(query, "Диалог приостановлен. Открой /admin.")
                await remove_buttons(bot, actor.ui.owner, query.message.message_id)
                return
        if actor.updates_panel(action[1]):
            actor.ui.updating.add(mid)
            try:
                await acknowledge(query)
                await run(actor, action[1], *action[2:], replace=mid)
            finally:
                actor.ui.updating.discard(mid)
            return
        actor.ui.forget(mid)
        await acknowledge(query)
        await remove_buttons(bot, actor.ui.owner, query.message.message_id)
        await run(actor, action[1], *action[2:])

    def link_prompt(actor, message):
        if (not actor.publisher or message.reply_to_message or message.forward_origin
                or not message_links.PREFIX.match((message.text or "").strip())):
            return None
        return next((mid for mid, edit in actor.publisher.edits.items() if edit[2] in message_links.ACTIONS), None)

    def expects_input(message: Message):
        parent = message.reply_to_message
        actor = authorized(message)
        if not actor or (parent and parent.chat.id != message.chat.id):
            return False
        if not parent:
            return bool(link_prompt(actor, message))
        return bool(parent.message_id in actor.inputs or
                    (actor.publisher and parent.message_id in actor.publisher.edits))

    @router.message(expects_input)
    async def correction(message: Message):
        actor = authorized(message)
        if not actor:
            return
        mid = message.reply_to_message.message_id if message.reply_to_message else link_prompt(actor, message)
        if not mid:
            return
        store.remember_service(actor.ui.owner, message.message_id)
        if mid in actor.inputs:
            return await run(actor, actor.save_input, actor.inputs.pop(mid), message.text or "")
        if (message.content_type != "text" or not message.text.strip()
                or message.text.strip().startswith("/")):
            await run(actor, actor.ui.post, "Пришли непустой текст ответом на запрос правки.")
            return
        edit = actor.publisher.edits.pop(mid)
        if edit[2] in message_links.ACTIONS:
            actor.ui.forget(mid)
            await remove_buttons(bot, actor.ui.owner, mid)
        await run(actor, actor.publisher.act, *edit, message.text, entities=message.entities)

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
            await Panels(bot, store, uid).post("Права изменились. Старое приглашение /news закрыто.")
            return
        await run(actor, actor.war.receive, message)

    async def review_input(uid, state):
        actor = actor_for(uid)
        if actor:
            # Во время простоя вход мог быть записан уже после создания панели.
            from .war import WarMenu
            pages = actor.war.pages
            actor.war = WarMenu(actor.ui, actor.publisher)
            actor.war.pages = pages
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
        await Panels(bot, store, uid).post("Доступ к /news или адресат изменился. Старый выбор закрыт.")

    if admin.service:
        admin.service.review_input = review_input
        admin.service.review_waiting = review_waiting
        admin.service.channel_panel = admin.channels

    def service_reply(message: Message):
        parent = message.reply_to_message
        return bool(parent and message.chat.type == "private"
                    and store.is_service(message.chat.id, parent.message_id))

    @router.message(service_reply)
    async def isolate(message: Message):
        # Просроченная правка и ответы на неё также остаются служебными.
        store.remember_service(message.chat.id, message.message_id)

    return router
