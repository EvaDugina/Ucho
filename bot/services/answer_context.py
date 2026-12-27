"""Настройки принадлежат чату. Вход ответа фиксируется до выбора настроения."""
from __future__ import annotations

from .. import request_runtime, userctx
from ..validation import safe_user_text
from . import apples, dialogue_memory, garden_time, garden_weather


def group(mode):
    return "free" if mode == "weather" else mode


def selected(record, mode):
    key = group(mode)
    saved = record.get("sources", {}).get(key, apples.DEFAULT_SOURCES[key])
    return [k for k in apples.SOURCES if k in saved]


def current(bot_id, mode):
    record = request_runtime.bot_state(request_runtime.load_state(), bot_id)
    return selected(record, mode)


def attach_question(message, metadata):
    """Одновременно с записью первого текста фиксируем, на какой вопрос он отвечает."""
    from .private_reply import _can_write

    parent = message.reply_to_message
    reply = metadata.get("reply")
    if parent and (not reply or reply["role"] != "assistant"):
        return
    if _can_write(message.bot, "question"):
        question = dialogue_memory.question_for(message.bot.id, parent.message_id if parent else None)
        if question:
            metadata["ask_event_id"] = question["event_id"]
            metadata["reply"] = reply or {"role": "assistant", "text": question["text"]}


def quote(message):
    original = message.reply_to_message
    if not original or original.chat.id != userctx.current_uid():
        return None
    author = original.from_user
    if author and author.id not in {message.bot.id, userctx.current_uid()}:
        return None
    # В выделенном фрагменте может остаться только аргумент команды.
    parent_text, _ = safe_user_text(original.text or original.caption or "")
    if parent_text.startswith("/") or (message.quote and not parent_text):
        # Старые файлы паузы могли оставить выделение без исходной подписи.
        return None
    text = message.quote.text if message.quote else original.text or original.caption
    if text and author:
        return {"role": "assistant" if author.is_bot else "user", "text": text}
    known = dialogue_memory.reply_for(message.bot.id, original.message_id)
    if not text:
        return known
    return {"role": known["role"] if known else "user", "text": text}


async def capture(bot_id, mode, sources, event, *, before=None, reply=None, recover=False):
    edition = apples.active_edition()
    if event:
        before = event["event_id"]
    data = garden_time.snapshot() if "time" in sources else {}
    if "place" in sources:
        data["place"] = edition.prompts[apples.PLACE_FILE].strip()
    conversation, complete = await dialogue_memory.collect(
        bot_id, event, edition, sources, before, reply, recover=recover,
    )
    data.update(conversation)
    request_runtime.check()
    if "weather" in sources:
        weather = await garden_weather.current()
        if weather:
            data["weather"] = {k: weather[k] for k in apples.WEATHER_FIELDS}
    states = {}
    for key in apples.SOURCES:
        field = "memories" if key == "memory" else key
        states[key] = ("выключено" if key not in sources else
                       "сбой обновления" if key == "memory" and not complete else
                       "передано" if data.get(field) else
                       "недоступно" if key == "weather" else "нет данных")
    snapshot = {"bot_id": bot_id, "mode": group(mode), "sources": list(sources), "states": states,
                "before": before, "data": data}
    if event and event["metadata"].get("ask_event_id") and not event.get("reply_to_message_id"):
        snapshot["automatic_question"] = True
    return snapshot


def legacy(bot_id, details, saved):
    """Старые снимки могли содержать только часть суток или пустой словарь."""
    data = dict(details.get("context", {}))
    if saved:
        data.update(saved["data"])
    if details.get("day_part"):
        data["day_part"] = details["day_part"]
    if details.get("weather"):
        data["weather"] = details["weather"]
    sources = [k for k in apples.SOURCES if k in data or k == "time" and "day_part" in data
               or k == "memory" and "memories" in data]
    return {"bot_id": bot_id, "mode": group(details["mode"]), "sources": sources, "data": data}
