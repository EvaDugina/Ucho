"""Заявка, доставка первой фразы и отправка частей групповой реплики."""
from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import config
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
        text="Как общаться с Лизой", url=f"https://t.me/{username}?start=g_{room.invite}",
    )]])


def member(status):
    return status.status in {"member", "administrator", "creator"} or bool(getattr(status, "is_member", False))


def remember(room, uid, sent):
    room.service.append([uid, sent.message_id])
    return sent.message_id


async def notify(bot, store, room):
    if room.stage == "pending" and not room.request_id:
        text = (f"Лизу добавили в группу «{room.title}». Приглашение от {room.invited_by}. "
                "Разрешить Лизе работать в этой группе?")
        markup = buttons(room, room.attempt, ("Разрешить", "allow"), ("Отклонить", "deny"))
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
    store.append(room, uid=0, at=first.get("at", now), text=voice.greeting(), ids=first.get("ids", []),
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
            sent = await send_group_part(bot, room.chat, voice.greeting(), keyboard=keyboard)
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


async def send_job(bot, store, room, job, text, now):
    parts = split_for_telegram(text)
    ids = job.setdefault("ids", [])
    for part in parts[len(ids):]:
        keyboard = None
        if job["kind"] == "sunday" and room.needs_button() and len(ids) + 1 == len(parts):
            keyboard = help_button(room, (await bot.me()).username)
        job["sending"] = True
        store.save(room)
        try:
            sent = await send_group_part(bot, room.chat, part, parent=job.get("mid", 0),
                                         thread=job.get("thread", 0), keyboard=keyboard)
        except (TelegramBadRequest, TelegramRetryAfter):
            job["sending"] = False
            store.save(room)
            raise
        ids.append(sent.message_id)
        job.update(sending=False, at=int(sent.date.timestamp()))
        store.save(room)
    at = job.get("at", now)
    store.append(room, uid=0, at=at, ids=ids, text=text, kind=job["kind"], mask=job.get("mask"),
                 parent=job.get("mid", 0), thread=job.get("thread", 0))
    room.appearance(at)
