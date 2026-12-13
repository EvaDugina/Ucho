"""Две личные книги Telegram. Только открытие дневника может вызвать модель."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
)

from .. import llm, model_context, request_runtime, session, session_log, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..voice_config import TELEGRAM_VOICES
from .session_messages import split_for_telegram

MOSCOW = ZoneInfo("Europe/Moscow")


def _file():
    return userctx.user_root() / f"_lisa_diary_{telegram_ids.current_bot_id()}.json"


def pages() -> list[dict]:
    path = _file()
    return json.loads(path.read_text("utf-8")) if path.exists() else []


def collection() -> list[dict]:
    items = {}
    chat = telegram_ids.ChatMessages.current()
    for event in session_log.iter_events(strict=True):
        details = event.get("metadata") or {}
        if (event.get("kind") == "reaction" and chat.owns(event) and details.get("exhibit")
                and details.get("answer_to") and not details.get("partial")):
            items.setdefault(details["answer_to"], {
                **details["exhibit"], "date": event["ts"], "source": details["answer_to"],
            })
    return sorted(items.values(), key=lambda item: item["date"])


def _conversation(chapter, after):
    turns = []
    author = None
    for event in session_log.conversation(session_log.session_events(chapter)):
        if event["event_id"] == after:
            turns.clear()
            author = None
        elif event["role"] == "user":
            author = event
        elif author and event.get("kind") == "reaction":
            details = event.get("metadata") or {}
            if details.get("partial"):
                continue
            mask = details.get("variant") or (details.get("voice") or {}).get("mask")
            turns.append({"turn": author["event_id"], "author": author["text"], "lisa": event["text"],
                          "mask": TELEGRAM_VOICES.get(mask, mask)})
            author = None
    remaining = 24_000
    recent = []
    for turn in reversed(turns):
        length = len(turn["author"]) + len(turn["lisa"])
        if remaining < length:
            if recent:
                break
            turn["lisa"] = turn["lisa"][:max(remaining - len(turn["author"]), remaining // 2)]
            turn["author"] = turn["author"][:remaining - len(turn["lisa"])]
        recent.append(turn)
        remaining -= length
    return recent[::-1]


async def _diary():
    async with session.lock_for(userctx.current_uid()):
        entries = pages()
        current = session.get()
        if current is None:
            return entries
        chapter = current.id
        earlier = [page for page in entries if page["chapter"] == chapter]
        turns = _conversation(chapter, earlier[-1]["turn"] if earlier else None)
        if not turns:
            return entries
        edition = model_context.edition()
        settings = edition.lisa_diary
        prior = earlier[-settings.memory:] if settings.memory else []
        data = {
            "today": datetime.now(MOSCOW).date().isoformat(), "conversation": turns,
            "pages": [{"date": p["date"][:10], "text": p["text"][:8000]} for p in prior],
        }
        await request_runtime.start_waiting()
        result = await llm.generate_json("lisa-diary", [
            {"role": "system", "content": edition.prompts["core/lisa.md"] + "\n\n" + settings.prompt()},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ], temperature=settings.temperature)
        request_runtime.check()
        entries.append({"turn": turns[-1]["turn"], "chapter": chapter, "date": datetime.now(MOSCOW).isoformat(),
                        "text": result["text"]})
        # До отправки в Telegram — повторное открытие после ошибки доставки не оплачивает новую страницу.
        atomic_write_json(_file(), entries)
        await request_runtime.finish_waiting()
        return entries


def _button(label, kind, index, part=0):
    return InlineKeyboardButton(text=label, callback_data=f"book:{kind}:{index}:{part}")


def card(kind, items, index, part=0):
    item = items[index]
    date = datetime.fromisoformat(item["date"]).astimezone(MOSCOW).strftime("%d.%m.%Y")
    if kind == "collection":
        text = f"№ {index + 1:03d}. {item['title']}\n{date}\n\n«{item['fragment']}»"
        if item.get("comment"):
            text += "\n\nЛиза\n" + item["comment"]
    else:
        text = f"Дневник Лизы · {date}\n\n{item['text']}"
    parts = split_for_telegram(text)
    nav = []
    if part > 0:
        nav.append(_button("← Начало" if part == 1 else "← Назад", kind, index, part - 1))
    elif index > 0:
        nav.append(_button("←", kind, index - 1))
    nav.append(_button(f"{index+1} / {len(items)}", "position", index))
    if part + 1 < len(parts):
        nav.append(_button("Далее →", kind, index, part + 1))
    elif index + 1 < len(items):
        nav.append(_button("→", kind, index + 1))
    rows = [nav]
    if kind == "collection":
        rows.append([_button("К исходной записи", "source", index)])
    return parts[part], InlineKeyboardMarkup(inline_keyboard=rows)


async def open_book(message: Message, kind: str):
    items = await _diary() if kind == "dnevnik" else collection()
    if not items:
        await message.answer("В дневнике пока нет записей." if kind == "dnevnik" else "Коллекция пока пуста.")
        return
    text, buttons = card(kind, items, len(items)-1)
    await message.answer(text, reply_markup=buttons)


async def navigate(callback: CallbackQuery):
    try:
        _, kind, raw_index, raw_part = callback.data.split(":")
        if not isinstance(callback.message, Message) or not raw_index.isdecimal() or not raw_part.isdecimal():
            raise ValueError
        if kind == "position":
            return await callback.answer()
        if kind not in {"collection", "dnevnik", "source"}:
            raise ValueError
        index, part = int(raw_index), int(raw_part)
        items = pages() if kind == "dnevnik" else collection()
        if kind == "source":
            source = session_log.find_event(items[index]["source"])
            if not source or source["role"] != "user":
                raise ValueError
            await callback.answer()
            mid = telegram_ids.ChatMessages.current().message_id(source)
            reply = ReplyParameters(message_id=mid, allow_sending_without_reply=True) if mid else None
            for chunk in split_for_telegram(source["text"]):
                await callback.message.answer(chunk, reply_parameters=reply)
            return
        text, buttons = card(kind, items, index, part)
    except (ValueError, IndexError):
        return await callback.answer("Действие недоступно")
    await callback.answer()
    try:
        await callback.message.edit_text(text, reply_markup=buttons)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
