"""Маршрут до личного AccessMiddleware. Действия группы не становятся личными ходами."""
from __future__ import annotations

import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ChatMemberUpdated, LinkPreviewOptions, Message, Update

from .. import config, request_runtime
from .. import lisa_lines as lines
from ..callbacks import acknowledge, remove_buttons, remove_stale
from ..owner.ledger import safe
from ..owner.reports import update_marks
from ..services import reply_quote
from . import consent, delivery, voice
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


# Новое сообщение заменяет прежнее только для одного участника и одной беседы.
# По действию, пришедшему от клиента, нельзя определить, что было ему предложено.
_CHOICES = {
    "terms": (("Разрешить", "accept"),),
    "ask": (("Позволяю", "grant"), ("Не сейчас", "later")),
    "allowed": (("Отозвать согласие", "revoke"),),
    "revoke_only": (("Отозвать согласие", "revoke"),),
    "details": (("Назад", "back"),),
    "revoked": (("Я передумал", "reopen"),),
}


async def _panel(runtime, room, uid, *, view=None, receipt=None):
    key = str(uid)
    item = consent.pending(room, uid)
    if item and view is None:
        view = "terms"
    view = view or ("allowed" if key in room.grants else "ask")
    nonce = token()
    options = {}
    if view in {"details", "revoke_only"}:
        text = lines.DETAILS.format(provider=config.LLM_PROVIDER_NAME)
    elif view == "revoked":
        text = lines.REVOKED
    elif view == "allowed":
        text = receipt or lines.ALLOWED
    else:
        text = lines.ASK

    actions = _CHOICES[view]
    markup = delivery.buttons(room, nonce, *actions)
    if view in {"ask", "allowed"}:
        label = "А что ты будешь помнить?" if view == "ask" else "А что ты помнишь?"
        extra = (label, "details")
        actions = (*actions, extra)
        markup.inline_keyboard.extend(delivery.buttons(room, nonce, extra).inline_keyboard)
    if view == "terms":
        text = consent.TERMS.format(title=room.title)
        target = await consent.url(runtime.bot, room, item, details=True)
        options = dict(entities=[consent.link(text, "данные вашего профиля Telegram", target)],
                       link_preview_options=LinkPreviewOptions(is_disabled=True), parse_mode=None)
    else:
        text = f"«{room.title}»\n\n{text}"
    sent = await runtime.bot.send_message(uid, text, reply_markup=markup, **options)
    previous = room.panels.get(key, {}).get("mid")
    mid = delivery.remember(room, uid, sent)
    room.panels[key] = {"mid": mid, "nonce": nonce, "actions": [action for _, action in actions]}
    if item:
        room.panels[key]["request"] = item["nonce"]
    if view == "revoke_only":
        room.panels[key]["revoke_only"] = True
    runtime.store.save(room)
    if previous and previous != mid:
        await remove_buttons(runtime.bot, uid, previous)


async def _notice(runtime, room, uid, text):
    sent = await runtime.bot.send_message(uid, f"«{room.title}»\n\n{text}")
    delivery.remember(room, uid, sent)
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


async def _participate(runtime, room, sender, action, nonce, mid, update_id):
    uid = sender.id
    key = str(uid)
    panel = room.panels.get(key, {})
    if panel.get("mid") != mid or panel.get("nonce") != nonce:
        return False
    # Сохранённые до обновления панели предлагали только выбор или отзыв.
    legacy = ("revoke",) if key in room.grants else ("grant", "later")
    if action not in panel.get("actions", legacy):
        return False
    current = not panel.get("revoke_only") and room.stage in {"active", "uncertain"}
    if action == "revoke" and key in room.grants:
        runtime.interrupt(room)
        consent.forget(runtime, room.chat, uid)
        runtime.store.revoke(room, uid)
        try:
            if current:
                await _panel(runtime, room, uid, view="revoked")
            else:
                await _notice(runtime, room, uid, lines.REVOKED)
        except (TelegramAPIError, TimeoutError) as exc:
            # Отзыв уже сохранён. Ошибка подтверждения не должна прервать
            # приём следующего чата или отменить сам отзыв.
            logging.getLogger(__name__).warning("revoke receipt unavailable: %s", type(exc).__name__)
        return True
    if not current:
        return False
    if action in {"details", "back"}:
        await _panel(runtime, room, uid, view="details" if action == "details" else None)
        return True
    if key in room.grants:
        return False
    if action == "accept":
        receipt = await consent.confirm(runtime, room, sender, panel.get("request"), update_id)
        if not receipt:
            if consent.pending(room, uid):
                await _notice(runtime, room, uid, consent.RETRY)
            return False
        await _panel(runtime, room, uid, receipt=receipt)
        return True
    # Обычная панель могла быть открыта ещё до первого обращения.
    if consent.pending(room, uid) and action != "later":
        await _panel(runtime, room, uid)
        return True
    if action == "reopen":
        await _panel(runtime, room, uid)
        return True
    if action == "grant":
        try:
            status = await runtime.bot.get_chat_member(room.chat, uid)
        except Exception:
            if room.admin:
                return False
            # При ограниченной видимости ссылку подтверждает только реальный Reply.
            room.panels[key] = {"await_reply": True}
            runtime.store.save(room)
            await _notice(runtime, room, uid, lines.CONFIRM)
            return True
        if not delivery.member(status):
            return False
        room.panels.pop(key)
        consent.forget(runtime, room.chat, uid)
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
        await remove_stale(query)
        return False
    async with runtime.locks[room.chat]:
        if runtime.rooms.get(room.chat) is not room:
            return False
        if action in OWNER_ACTIONS:
            if uid != config.OWNER_TELEGRAM_ID:
                return False
            accepted = await _owner(runtime, room, action, nonce, msg.message_id)
            # Временный запрет повтора доставки не закрывает остальные решения.
            current = ((room.stage == "pending" and room.request_id == msg.message_id)
                       or (room.stage == "uncertain" and room.notice_id == msg.message_id)
                       or any(x.get("notice_id") == msg.message_id for x in room.unconfirmed.values()))
        else:
            accepted = await _participate(runtime, room, query.from_user, action, nonce, msg.message_id, update_id)
            if accepted and action in {"details", "back", "reopen"}:
                return True  # Предыдущую разметку уже сняла _panel.
            current = room.panels.get(str(uid), {}).get("mid") == msg.message_id
    if accepted:
        await remove_buttons(runtime.bot, uid, msg.message_id)
    elif not current:
        await remove_stale(query)
    return accepted


def is_revocation(query):
    # Только маршрутизация. Участник, приглашение, nonce и экран проверяются в callback.
    parts = (query.data or "").split(":")
    return len(parts) == 4 and parts[0] == "grp" and parts[-1] == "revoke"


def mine(text):
    match = LINK.fullmatch(text or "")
    return bool(match and match.group(1) == "mine")


def consent_link(text):
    match = LINK.fullmatch(text or "")
    return match and consent.LINK.fullmatch(match.group(1))


def consent_choice(query):
    fields = (query.data or "").split(":")
    if len(fields) == 3 and fields[0] == "notice":
        return fields[-1] == "accept"
    return len(fields) == 4 and fields[0] == "grp" and fields[-1] in {"accept", "back"}


def _direct(runtime, room, message):
    original = message.reply_to_message
    if not (original and original.chat.id == room.chat and original.from_user
            and original.from_user.id == runtime.bot.id
            and (not message.is_topic_message or original.message_thread_id == message.message_thread_id)):
        return False
    # При ручном подтверждении ID не был известен до первого ответа.
    greeting = voice.greeting()
    if (not room.first.get("ids") and original.text in (greeting, greeting.replace("\n", " "))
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
    offer = None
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
        offline = getattr(runtime, 'offline', None)
        mentioned = bool(not direct and message.text and message.entities
                         and await consent.mentioned(runtime.bot, message))
        # Проверка упоминания может уступить управление переключению обслуживания.
        away = runtime.admin and (runtime.admin.book.epoch or offline)
        if not room.admin and not direct and not mentioned:
            return
        text = (message.text or "").strip()
        uid = user.id if user and not user.is_bot and not message.sender_chat else None
        valid_text = bool(uid and text and not text.startswith("/") and not message.forward_origin
                          and not message.is_automatic_forward and not message.external_reply)
        addressed = valid_text and (direct or mentioned)
        confirmed = valid_text and direct and room.panels.get(str(uid), {}).get("await_reply")
        if confirmed:
            consent.forget(runtime, chat, uid)
            room.panels.pop(str(uid))
            runtime.store.grant(room, uid, update_id)
        if valid_text and str(uid) in room.grants:
            parent = message.reply_to_message
            thread = consent.topic(message)
            if direct:
                runtime.store.bind_reply(room, parent, thread)
            row = runtime.store.append(
                room, uid=uid, text=message.text, ids=[mid], at=at, thread=thread, sender=user,
                entities=reply_quote.source(message, message.text).get("entities") if addressed else None,
                parent=parent.message_id if parent and parent.chat.id == chat else 0,
                kind=("away_direct" if direct else "away_tag" if mentioned else "away_talk") if away
                else ("direct" if addressed else "message"), maintenance=away or None,
                wartime=runtime.admin.book.maintenance_wartime if away and runtime.admin.book.epoch else None,
            )
            if away and (direct or mentioned):
                runtime.admin.away.collect_group(room, row, offline=offline)
        else:
            room.arrived(mid, at)
        runtime.interrupt(room, automatic_only=True)
        if addressed and str(uid) not in room.grants and (not away or offline):
            offer = consent.prepare(runtime, room, message)
        runtime.store.save(room)
        if room.replies:
            runtime.enqueue(room)
        if confirmed:
            await _panel(runtime, room, uid)
    if offer:
        await request_runtime.after_admission(offer)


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
            else:
                consent.forget(runtime, room.chat, user.id)
                if user.id in room.known:
                    room.known.remove(user.id)
            runtime.store.save(room)

    @router.callback_query(F.data.startswith("notice:"))
    async def answer_notice(query: CallbackQuery, event_update: Update):
        result = await consent.confirm_card(runtime, query, event_update.update_id)
        if not runtime.replaying:
            await acknowledge(query, result)
        return result in {consent.ACCEPTED, consent.REPEAT}

    @router.callback_query(F.data.startswith("grp:"))
    async def manage(query: CallbackQuery, event_update: Update):
        if not runtime.replaying:
            await acknowledge(query)
        return await callback(runtime, query, event_update.update_id)

    @router.message(F.chat.type == "private", F.text.regexp(LINK))
    async def open_panel(message: Message):
        uid = message.chat.id
        if not message.from_user or message.from_user.id != uid or message.from_user.is_bot:
            return
        if match := consent_link(message.text):
            action, invite, nonce = match.groups()
            room = runtime.room_for(invite)
            if room:
                async with runtime.locks[room.chat]:
                    item = consent.pending(room, uid)
                    if runtime.rooms.get(room.chat) is room and item and item["nonce"] == nonce:
                        await _panel(runtime, room, uid, view="details" if action == "info" else "terms")
            return
        room = None if mine(message.text) else runtime.room_for(LINK.fullmatch(message.text).group(1))
        # У старых снимков нет соответствия между устаревшей ссылкой и группой.
        # По такой ссылке и по /start g_mine доступны только собственные отзывы.
        candidates = [room] if room else [r for r in runtime.rooms.values() if str(uid) in r.grants]
        for current in candidates:
            async with runtime.locks[current.chat]:
                if runtime.rooms[current.chat] is not current:
                    continue
                revoke_only = not room or current.stage not in {"active", "uncertain"}
                if not revoke_only or str(uid) in current.grants:
                    await _panel(runtime, current, uid, view="revoke_only" if revoke_only else None)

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
