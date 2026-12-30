"""Заявка, доставка первой фразы и отправка частей групповой реплики."""
from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import config, formatting
from .. import lisa_lines as lines
from ..services.session_messages import send_group_part, split_for_telegram
from . import voice
from .state import token


def buttons(room, nonce, *choices):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data=f"grp:{room.invite}:{nonce}:{action}")
        for label, action in choices
    ]])


def help_button(room, username):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Как со мной заговорить?", url=f"https://t.me/{username}?start=g_{room.invite}",
    )]])


def member(status):
    return status.status in {"member", "administrator", "creator"} or bool(getattr(status, "is_member", False))


def remember(room, uid, sent):
    room.service.append([uid, sent.message_id])
    return sent.message_id


async def notify(bot, store, room):
    if room.stage == "pending" and not room.request_id:
        text = lines.INVITATION.format(title=room.title)
        markup = buttons(room, room.attempt, ("Ступай", "allow"), ("Не ходи", "deny"))
        sent = await bot.send_message(config.OWNER_TELEGRAM_ID, text, reply_markup=markup)
        room.request_id = remember(room, config.OWNER_TELEGRAM_ID, sent)
        store.save(room)
    elif room.stage == "uncertain" and not room.notice_id:
        text = (f"Telegram не подтвердил отправку первой реплики в группу «{room.title}». "
                "Проверь, появилась ли там фраза про серебро.")
        markup = buttons(room, room.attempt, ("Уже отправлено", "seen"), ("Отправить ещё раз", "again"))
        sent = await bot.send_message(config.OWNER_TELEGRAM_ID, text, reply_markup=markup)
        room.notice_id = remember(room, config.OWNER_TELEGRAM_ID, sent)
        store.save(room)


def confirm_first(store, room, now):
    first = room.first
    text = voice.greeting()
    store.append(room, uid=0, at=first.get("at", now), text=text, ids=first.get("ids", []),
                 entities=voice.greeting_entities(text),
                 kind="first" if first.get("ids") else "manual")
    room.stage = "active"
    room.appearance(first.get("at", now))
    room.attempt = token()
    store.save(room)


async def welcome(bot, store, room, now):
    first = room.first
    if first.get("ids"):
        confirm_first(store, room, now)
        return
    if not first.get("sending"):
        keyboard = help_button(room, (await bot.me()).username)
        first.update(sending=True, at=now)
        store.save(room)
        try:
            text = voice.greeting()
            sent = await send_group_part(bot, room.chat, text, keyboard=keyboard, entities=voice.greeting_entities(text))
        except (TelegramBadRequest, TelegramRetryAfter):
            # Явный отказ Telegram отличается от тайм-аута с неизвестным исходом.
            first.clear()
            store.save(room)
            raise
        except Exception:
            pass
        else:
            first.update(ids=[sent.message_id], at=int(sent.date.timestamp()), sending=False)
            store.save(room)
            confirm_first(store, room, now)
            return
    room.stage = "uncertain"
    room.attempt = token()
    room.notice_id = 0
    store.save(room)
    await notify(bot, store, room)


def progress(job):
    return len(job.get("ids", [])) + len(job.get("manual_parts", []))


async def notify_delivery(bot, store, room):
    for nonce, job in room.unconfirmed.items():
        if job.get("notice_id"):
            continue
        part = progress(job) + 1
        total = len(split_for_telegram(job["text"]))
        detail = f" в ответ на сообщение №{job['mid']}" if job.get("mid") else ""
        text = (f"Telegram не подтвердил отправку в группу «{room.title}»{detail}. "
                f"Проверь часть {part} из {total}. Повтор может создать дубликат.")
        markup = buttons(room, nonce, ("Уже отправлено", "seen"), ("Повторить часть", "again"),
                         ("Пропустить", "skip"))
        sent = await bot.send_message(config.OWNER_TELEGRAM_ID, text, reply_markup=markup)
        job["notice_id"] = remember(room, config.OWNER_TELEGRAM_ID, sent)
        store.save(room)


async def tracked_part(bot, room, job, part, now, persist, *, on_refusal=None, **options):
    """Незакрытая попытка на диске означает неизвестный результат, даже после остановки."""
    job.update(sending=True, attempt_at=now, attempt_mid=room.last_mid, attempt_seq=room.seq)
    try:
        persist()
    except Exception:
        job["sending"] = False
        raise
    try:
        sent = await send_group_part(bot, room.chat, part, **options)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter) as exc:
        job["sending"] = False
        # Причина остановки и снятие признака отправки должны пережить сбой вместе.
        if on_refusal:
            on_refusal(exc)
        persist()
        raise
    job.setdefault("ids", []).append(sent.message_id)
    job.update(sending=False, at=int(sent.date.timestamp()))
    persist()


async def send_job(bot, store, room, job, text, now):
    def omit_quote():
        job.pop("reply_quote", None)
        store.save(room)

    parts = split_for_telegram(text)
    marks = list(formatting.per_part(parts, job.get("entities", [])))
    for part in parts[progress(job):]:
        keyboard = None
        if job["kind"] == "sunday" and room.needs_button() and progress(job) + 1 == len(parts):
            keyboard = help_button(room, (await bot.me()).username)
        try:
            await tracked_part(bot, room, job, part, now, lambda: store.save(room),
                               parent=job.get("mid", 0), thread=job.get("thread", 0), keyboard=keyboard,
                               quote=job.get("reply_quote") if not progress(job) else None, on_rejected=omit_quote,
                               entities=marks[progress(job)])
        except BaseException:
            # Включая отмену при остановке процесса. Повтор без проверки может
            # продублировать уже принятую Telegram часть.
            if job.get("sending"):
                room.hold_delivery(job, now)
                store.save(room)
            raise
    confirm_job(store, room, job, now)


def resolve_job(store, room, nonce, seen, now):
    job = room.unconfirmed[nonce]
    complete = seen and progress(job) + 1 == len(split_for_telegram(job["text"]))
    if not complete and job["kind"] != "reply" and (
        room.presence != "active" or not room.admin or room.automatic or room.replies or room.seq != job["seq"]
        or room.last_mid != job.get("attempt_mid")
    ):
        # За время ручной проверки беседа могла возобновиться.
        return False
    if not complete and not room.available:
        return False
    if seen:
        job["at"] = job.get("attempt_at", now)
        job.setdefault("manual_parts", []).append([progress(job), job["at"], now])
    job.pop("notice_id")
    job["sending"] = False
    del room.unconfirmed[nonce]
    if complete:
        confirm_job(store, room, job, now)
    elif job["kind"] == "reply":
        room.replies.append(job)
    else:
        job["resumed"] = True
        room.automatic = job
    store.save(room)
    return True


def confirm_job(store, room, job, now):
    at = job.get("at", now)
    quote = job.get("reply_quote")
    store.append(room, uid=0, at=at, ids=job.get("ids", []), text=job["text"], kind=job["kind"],
                 quote_range=[quote["quote_position"], formatting.units(quote["quote"])] if quote else None,
                 mask=job.get("mask"), parent=job.get("mid", 0), thread=job.get("thread", 0),
                 own=job.get("uid") == config.OWNER_TELEGRAM_ID, entities=job.get("entities"),
                 missing=job.get("manual_parts"), boundary=job.get("attempt_seq"), wartime=job.get("wartime"))
    if at >= room.last_at and room.last_mid == job.get("attempt_mid", room.last_mid):
        room.appearance(at)
