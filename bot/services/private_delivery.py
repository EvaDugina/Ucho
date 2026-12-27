"""Одна незавершённая доставка на личный запрос. Только явный Reply даёт согласие."""
from __future__ import annotations

import asyncio
import logging

from aiogram.types import ForceReply

from .. import model_context, session, session_log, userctx
from .. import request_runtime as runtime
from ..owner.ledger import office
from ..repositories import request_state as journal
from ..validation import safe_chat_html
from . import dialogue_pause

log = logging.getLogger(__name__)
ASK = "Не уверена, дошло ли моё письмо. Прислать его ещё раз?"
MORE = "Не уверена, дошло ли продолжение. Дослать его?"
CHOICES = " Ответь на это сообщение «да», «дошло» или «нет»."


def current(bot_id):
    return journal.bot_state(journal.load_state(), bot_id)["latest"].get("delivery")


def save(letter):
    state = journal.load_state()
    record = journal.bot_state(state, letter["bot"])
    latest = record["latest"]
    if latest.get("id") != letter["request"] or userctx.current_uid() != letter["uid"]:
        return False
    latest["delivery"] = letter
    if letter.get("prompt"):
        record["delivery_prompt"] = letter["prompt"]
    journal.save_state(state)
    return True


def begin(bot, uid, parts, metadata, kind, q_num, reply):
    request = runtime.current()
    if request is None or model_context.experiment.get() or not metadata.get("mode"):
        return None
    letter = dict(bot=bot.id, uid=uid, request=request.id, session=session.get().id,
                  status="sending", parts=parts, ids=[], metadata=dict(metadata), version=1,
                  kind=kind, q_num=q_num, reply=reply, index=0)
    if not save(letter):
        raise asyncio.CancelledError
    return letter


def confirm(letter, mid):
    letter["ids"].append(mid)
    letter["index"] = len(letter["ids"])
    if letter["index"] == len(letter["parts"]):
        letter["status"] = "sent"
    save(letter)


def reconcile(bot_id, latest):
    """Подтверждённый ответ можно дописать в журнал без повторной отправки."""
    letter = latest.get("delivery")
    if not letter or letter["status"] != "sent" or letter.get("recorded"):
        return
    ids = letter["ids"]
    if (not ids or len(ids) != len(letter["parts"]) or letter["bot"] != bot_id
            or letter["uid"] != userctx.current_uid() or latest["id"] != letter["request"]):
        raise ValueError("invalid confirmed delivery")
    sid = letter["session"]
    text = "".join(letter["parts"])
    for row in session_log.iter_events(strict=True, sessions={sid}):
        if (row["session_id"] != sid or row.get("telegram_bot_id") != bot_id
                or row["role"] != "assistant" or row["metadata"].get("partial")):
            continue
        if row.get("telegram_message_ids", [row.get("telegram_message_id")]) == ids:
            if row["text"] != text:
                raise ValueError("conflicting delivery")
            break
    else:
        session_log.append_required(session_id=sid, role="assistant", kind=letter["kind"],
                                    text=text, message_ids=ids, message_id=ids[0], q_num=letter["q_num"],
                                    reply_to_message_id=letter["reply"], metadata=letter["metadata"])
    letter["recorded"] = True
    save(letter)


def permitted(bot, letter):
    from .private_reply import _can_manage, _can_write

    meta = letter["metadata"]
    service = office(bot)
    return (bot.id == letter["bot"] and letter["uid"] == userctx.current_uid()
            and (not service or not service.book.epoch or _can_manage())
            and (meta["mode"] == "reaction" or _can_write(bot, meta["mode"], meta)))


async def clarify(bot):
    record = journal.bot_state(journal.load_state(), bot.id)
    latest = record["latest"]
    reconcile(bot.id, latest)
    letter = latest.get("delivery")
    if not letter:
        return
    if letter["status"] == "resend_requested":
        if record.get("backlog", {}).get("messages") or any(b["messages"] for b in record.get("returns", [])):
            return
        await fulfill(bot, letter)
        return
    if letter["status"] not in {"sending", "resending", "resend_unknown", "ask_again"}:
        return
    # Даже при обрыве на самом вопросе второй вопрос автоматически не отправляется.
    letter.pop("prompt", None)
    letter["status"] = "unknown"
    if not save(letter) or not permitted(bot, letter):
        return
    uid = letter["uid"]
    prompt = MORE if letter["ids"] else ASK
    try:
        sent = await bot.send_message(uid, prompt + CHOICES, reply_markup=ForceReply())
    except Exception:
        log.warning("delivery clarification unavailable uid=%s", uid)
        return
    letter["prompt"] = sent.message_id
    save(letter)
    if service := office(bot):
        service.ui.store.remember_service(uid, sent.message_id)


def addressed(message):
    parent = message.reply_to_message
    if (not parent or parent.chat.id != message.chat.id or not message.from_user
            or dialogue_pause.paused(message.bot.id, message.chat.id)):
        return False
    if message.chat.type != "private" or message.chat.id != message.from_user.id or message.from_user.is_bot:
        return False
    with userctx.user_scope(message.chat.id):
        if userctx.user_root().is_symlink():
            return False
        record = journal.bot_state(journal.load_state(), message.bot.id)
        return record.get("delivery_prompt") == parent.message_id


def decide(message, letter):
    """Меняем состояние в памяти. Вызывающий сохраняет его до подтверждения входа."""
    parent = message.reply_to_message
    if (not letter or not parent or parent.chat.id != message.chat.id
            or (parent.from_user and parent.from_user.id != message.bot.id)
            or message.chat.id != letter["uid"] or message.from_user.id != letter["uid"]
            or letter.get("prompt") != parent.message_id or letter["status"] != "unknown"
            or letter.get("decision") == message.message_id or not permitted(message.bot, letter)):
        return False
    answer = (message.text or "").strip().casefold().rstrip(".!")
    if answer in {"дошло", "получил", "получила", "уже дошло"}:
        letter["status"] = "confirmed_by_user"
    elif answer in {"нет", "не надо", "отмена"}:
        letter["status"] = "declined"
    elif answer in {"да", "пришли", "повтори", "дошли продолжение"}:
        letter["status"] = "resend_requested"
    else:
        letter["status"] = "ask_again"
    letter["decision"] = message.message_id
    return True


async def fulfill(bot, letter):
    if not permitted(bot, letter):
        return
    letter["status"] = "resending"
    if save(letter):
        await resend(bot, letter)


async def respond(message):
    uid, bot = message.chat.id, message.bot
    with userctx.user_scope(uid):
        async with runtime.admission_lock(bot.id, uid):
            letter = current(bot.id)
            if not decide(message, letter) or not save(letter):
                return
            if letter["status"] in {"resend_requested", "ask_again"}:
                await clarify(bot)


async def resend(bot, letter):
    from .session_messages import pre_entity

    try:
        for part in letter["parts"][letter["index"]:]:
            if not permitted(bot, letter):
                return
            if letter["metadata"]["mode"] == "poem":
                sent = await bot.send_message(letter["uid"], part, entities=[pre_entity(part)])
            else:
                sent = await bot.send_message(letter["uid"], safe_chat_html(part), parse_mode="HTML")
            confirm(letter, sent.message_id)
    except (Exception, asyncio.CancelledError):
        letter["status"] = "resend_unknown"
        save(letter)
        raise
    reconcile(bot.id, journal.bot_state(journal.load_state(),bot.id)["latest"])
