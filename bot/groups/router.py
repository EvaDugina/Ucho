"""Маршрут до личного AccessMiddleware. Действия группы не становятся личными ходами."""
from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, Update

from .. import config
from ..owner.ledger import safe
from ..owner.reports import update_marks
from . import delivery, voice
from .state import token

GROUP_TYPES = {"group", "supergroup"}
LINK = re.compile(r"^/start(?:@\w+)?\s+g_([\w-]+)\s*$")
OWNER_ACTIONS = {"allow", "deny", "again", "seen", "skip"}
# Служебные обновления состава и реакции не означают продолжение разговора.
CONTENT = {
    "text", "photo", "video", "audio", "document", "voice", "video_note", "animation",
    "sticker", "contact", "dice", "game", "poll", "venue", "location", "story",
    "paid_media", "invoice", "checklist",
}


async def _panel(runtime, room, uid, prefix="", *, revoke_only=False):
    allowed = str(uid) in room.grants
    nonce = token()
    if allowed:
        text = ("Обработка сообщений разрешена. При отзыве Лиза удалит твои сообщения из "
                "архива этой группы и перестанет их учитывать. В самом Telegram они останутся. "
                "Все свои согласия можно открыть в личном чате через /start g_mine.")
        actions = [("Отозвать согласие", "revoke")]
    else:
        text = ("Ответь через «Ответить» на реплику Лизы. В обычном режиме Лиза видит эти обращения. "
                "Когда она администратор, она также учитывает текст общей беседы и иногда пишет после паузы. "
                "Любое сообщение отодвигает её на 20 минут.\n\n"
                "Если разрешишь, Лиза сохранит в отдельном архиве этой группы твои новые тексты, "
                "связи ответов, время и идентификаторы без очистки по сроку. "
                f"Текст передаётся модели через {config.LLM_PROVIDER_NAME} для выбора настроения, "
                "ответов и наблюдений, которые увидит вся группа. Доступ можно отозвать здесь "
                "и удалить свои тексты из архива. Не пересылай чужие данные.")
        actions = [("Разрешить", "grant"), ("Не сейчас", "later")]
    text += ("\n\nПри подготовке публикации администратор бота, который состоит в группе, "
             "может увидеть выбранную Лизой реплику и черновик. Если он выйдет из группы, "
             "заявка с цитатой сохранится. При согласовании владелец увидит черновик и выбранную "
             "реплику, даже если сам не состоит в группе. Отзыв согласия отменяет зависимые черновики."
             "\n\nМодель видит твои сообщения дословно. Вместо имени автора она получает "
             "постоянный код для этой беседы. После повторного согласия код останется "
             "прежним, а удалённые сообщения не вернутся.\n\n"
             "С разрешением на сообщения Лиза учитывает и твои реакции на её реплики. "
             "Владелец и администраторы видят статистику без имён. При отзыве твои реакции исключаются. "
             "Анонимные итоги Telegram останутся.")
    sent = await runtime.bot.send_message(
        uid, f"«{room.title}»\n{prefix}{text}", reply_markup=delivery.buttons(room, nonce, *actions),
    )
    mid = delivery.remember(room, uid, sent)
    room.panels[str(uid)] = {"mid": mid, "nonce": nonce}
    if revoke_only:
        room.panels[str(uid)]["revoke_only"] = True
    runtime.store.save(room)


async def _owner(runtime, room, action, nonce, mid):
    job = room.unconfirmed.get(nonce)
    if job and action in {"seen", "again", "skip"}:
        if room.stage != "active" or job.get("notice_id") != mid:
            return False
        if action == "skip":
            del room.unconfirmed[nonce]
            runtime.store.save(room)
            return True
        if action == "again" and (runtime.paused() or
                (job["kind"] != "reply" and runtime.admin and runtime.admin.book.stop)):
            return False
        if not room.available and action == "again":
            return False
        if not runtime.replaying and not await runtime.check(room):
            return False
        if not delivery.resolve_job(runtime.store, room, nonce, action == "seen", runtime.now()):
            return False
        runtime.enqueue(room)
        return True
    if nonce != room.attempt or action == "skip":
        return False
    if action in {"allow", "deny"}:
        if room.stage != "pending" or mid != room.request_id:
            return False
    elif room.stage != "uncertain" or mid != room.notice_id:
        return False
    if not runtime.replaying and not await runtime.check(room):
        return False
    if action == "seen":
        delivery.confirm_first(runtime.store, room, runtime.now())
    else:
        room.stage = "leaving" if action == "deny" else "approved"
        room.first = {}
        room.attempt = token()
        room.retry_at = 0
        runtime.store.save(room)
        runtime.enqueue(room)
    return True


async def _participate(runtime, room, uid, action, nonce, mid, update_id):
    key = str(uid)
    panel = room.panels.get(key, {})
    if panel.get("mid") != mid or panel.get("nonce") != nonce:
        return False
    if action == "revoke" and key in room.grants:
        runtime.interrupt(room)
        runtime.store.revoke(room, uid)
        text = "Согласие отозвано. Твои сообщения удалены из архива группы. Личные реакции исключены."
        if panel.get("revoke_only") or room.stage not in {"active", "uncertain"}:
            sent = await runtime.bot.send_message(uid, f"«{room.title}»\n{text}")
            delivery.remember(room, uid, sent)
            runtime.store.save(room)
        else:
            await _panel(runtime, room, uid, text + "\n\n")
        return True
    if panel.get("revoke_only") or room.stage not in {"active", "uncertain"} or key in room.grants:
        return False
    if action == "grant":
        try:
            status = await runtime.bot.get_chat_member(room.chat, uid)
        except Exception:
            if room.admin:
                return False
            # При ограниченной видимости ссылку подтверждает только реальный Reply.
            room.panels[key] = {"await_reply": True}
            runtime.store.save(room)
            sent = await runtime.bot.send_message(
                uid, f"Для «{room.title}» подтверди участие ответом на реплику Лизы в группе.",
            )
            delivery.remember(room, uid, sent)
            runtime.store.save(room)
            return True
        if not delivery.member(status):
            return False
        room.panels.pop(key)
        runtime.store.grant(room, uid, update_id)
        await _panel(runtime, room, uid)
        return True
    if action == "later":
        room.panels.pop(key)
        runtime.store.save(room)
        return True
    return False


async def callback(runtime, query, update_id=0):
    msg, uid = query.message, query.from_user.id
    fields = query.data.split(":")
    if (not msg or msg.chat.type != "private" or msg.chat.id != uid
            or query.from_user.is_bot or len(fields) != 4):
        return False
    _, invite, nonce, action = fields
    room = runtime.room_for(invite)
    if not room:
        return False
    async with runtime.locks[room.chat]:
        if runtime.rooms.get(room.chat) is not room:
            return False
        if action in OWNER_ACTIONS:
            if uid != config.OWNER_TELEGRAM_ID:
                return False
            return await _owner(runtime, room, action, nonce, msg.message_id)
        return await _participate(runtime, room, uid, action, nonce, msg.message_id, update_id)


def _direct(runtime, room, message):
    original = message.reply_to_message
    if not (original and original.chat.id == room.chat and original.from_user
            and original.from_user.id == runtime.bot.id
            and (not message.is_topic_message or original.message_thread_id == message.message_thread_id)):
        return False
    # При ручном подтверждении ID не был известен до первого ответа.
    if (not room.first.get("ids") and original.text == voice.greeting()
            and original.date.timestamp() >= room.joined):
        room.first["ids"] = [original.message_id]
    return True


async def incoming(runtime, message, update_id=0):
    chat = message.chat.id
    room = runtime.rooms.get(chat)
    if runtime.admin and (message.migrate_to_chat_id or message.migrate_from_chat_id):
        runtime.admin.directory.migrate(message.migrate_from_chat_id or chat,
                                        message.migrate_to_chat_id or chat)
        return
    if room and message.new_chat_title:
        async with runtime.locks[chat]:
            if (runtime.rooms[chat] is room and room.stage != "left"
                    and message.date.timestamp() >= room.joined and room.rename(message.new_chat_title)):
                runtime.store.save(room)
        return
    if not room or message.content_type not in CONTENT:
        return
    async with runtime.locks[chat]:
        if (runtime.rooms[chat] is not room or not room.available
                or message.message_id <= room.last_mid or message.date.timestamp() < room.joined):
            return
        user = message.from_user
        if user and user.is_bot and not message.sender_chat:
            return
        mid = message.message_id
        at = int(message.date.timestamp())
        direct = _direct(runtime, room, message)
        away = runtime.admin and runtime.admin.book.epoch
        mentioned = bool(away and not direct and message.text and message.entities
                         and await runtime.admin.away.mentioned(message))
        if not room.admin and not direct and not mentioned:
            return
        text = (message.text or "").strip()
        uid = user.id if user and not user.is_bot and not message.sender_chat else None
        valid_text = bool(uid and text and not text.startswith("/") and not message.forward_origin
                          and not message.is_automatic_forward and not message.external_reply)
        confirmed = valid_text and direct and room.panels.get(str(uid), {}).get("await_reply")
        if confirmed:
            room.panels.pop(str(uid))
            runtime.store.grant(room, uid, update_id)
        if valid_text and str(uid) in room.grants:
            parent = message.reply_to_message
            thread = (message.message_thread_id or 0) if message.is_topic_message else 0
            if direct:
                runtime.store.bind_reply(room, parent, thread)
            row = runtime.store.append(
                room, uid=uid, text=message.text, ids=[mid], at=at, thread=thread,
                parent=parent.message_id if parent and parent.chat.id == chat else 0,
                kind=("away_direct" if direct else "away_tag" if mentioned else "away_talk") if away
                else ("direct" if direct else "message"), maintenance=away or None,
            )
            if away and (direct or mentioned):
                runtime.admin.away.collect_group(room, row)
        else:
            room.arrived(mid, at)
        runtime.interrupt(room, automatic_only=True)
        runtime.store.save(room)
        if room.replies:
            runtime.enqueue(room)
        if confirmed:
            await _panel(runtime, room, uid)


def make_router(runtime):
    router = Router(name="groups")

    @router.message_reaction(F.chat.type.in_(GROUP_TYPES))
    @router.message_reaction_count(F.chat.type.in_(GROUP_TYPES))
    async def reaction(event, event_update: Update):
        if runtime.admin:
            async with runtime.locks[event.chat.id]:
                safe(update_marks, runtime.admin.book, runtime.rooms.get(event.chat.id), event, event_update.update_id)

    @router.my_chat_member(F.chat.type.in_(GROUP_TYPES))
    async def membership(event: ChatMemberUpdated, event_update: Update):
        await runtime.membership(event, event_update.update_id)

    @router.chat_member(F.chat.type.in_(GROUP_TYPES))
    async def roster(event: ChatMemberUpdated):
        async with runtime.locks[event.chat.id]:
            room = runtime.rooms.get(event.chat.id)
            user = event.new_chat_member.user
            if not room or not room.admin or user.is_bot or room.stage == "left":
                return
            if delivery.member(event.new_chat_member):
                room.know(user.id)
            elif user.id in room.known:
                room.known.remove(user.id)
            runtime.store.save(room)

    @router.callback_query(F.data.startswith("grp:"))
    async def manage(query: CallbackQuery, event_update: Update):
        ok = await callback(runtime, query, event_update.update_id)
        if not runtime.replaying:
            await query.answer("Готово" if ok else "Кнопка недоступна или устарела.")

    @router.message(F.chat.type == "private", F.text.regexp(LINK))
    async def open_panel(message: Message):
        uid = message.chat.id
        if not message.from_user or message.from_user.id != uid or message.from_user.is_bot:
            return
        room = runtime.room_for(LINK.fullmatch(message.text).group(1))
        # У старых снимков нет соответствия между устаревшей ссылкой и группой.
        # По такой ссылке и по /start g_mine доступны только собственные отзывы.
        candidates = [room] if room else [r for r in runtime.rooms.values() if str(uid) in r.grants]
        for current in candidates:
            async with runtime.locks[current.chat]:
                if runtime.rooms[current.chat] is not current:
                    continue
                revoke_only = not room or current.stage not in {"active", "uncertain"}
                if not revoke_only or str(uid) in current.grants:
                    await _panel(runtime, current, uid, revoke_only=revoke_only)

    def service_reply(message: Message):
        original = message.reply_to_message
        return bool(original and message.chat.type == "private"
                    and runtime.store.is_service(message.chat.id, original.message_id))

    @router.message(service_reply)
    async def ignore_service_reply(message: Message):
        # Служебная цитата не связывается с личным /ask и не попадает в память.
        return

    @router.message(F.chat.type.in_(GROUP_TYPES))
    async def receive(message: Message, event_update: Update):
        await incoming(runtime, message, event_update.update_id)

    return router
