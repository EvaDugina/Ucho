"""Тетрадь и экскурсии читают завершённые ходы, не создавая событий переписки."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from aiohttp import web

from .. import llm, model_context
from ..errors import LLMError
from ..voice_config import original_prompt
from .chat import now_ms
from .generation import Experiment

TRANSCRIPT_LIMIT = 24_000
PAGE_LIMIT = 8_000
MOSCOW = ZoneInfo("Europe/Moscow")


def dated(item):
    return {**item, "date": datetime.fromtimestamp(item["created"] / 1000, MOSCOW).date().isoformat()}


def collection(chat):
    return [dict(turn=t["id"], **t["exhibit"]) for t in chat.turns if t.get("exhibit")]


def conversation(chat, since):
    """Оставляем последние реплики. Трассы, профиль и сообщения об ошибках сюда не входят."""
    result = []
    remaining = TRANSCRIPT_LIMIT
    for turn in reversed(chat.turns):
        if turn["id"] <= since or remaining <= 0:
            break
        if turn.get("task") not in {"reaction", "ask"} or turn["status"] != "готово":
            continue
        answer = "\n".join(m["text"] for m in turn["messages"] if m.get("text"))
        if not answer:
            continue
        author = turn["input"]
        if len(author) + len(answer) > remaining:
            if result:
                break
            answer = answer[:max(remaining - len(author), remaining // 2)]
            author = author[:remaining - len(answer)]
        result.append({"turn": turn["id"], "author": author, "lisa": answer, "mask": turn.get("voiceName")})
        remaining -= len(author) + len(answer)
    return result[::-1]


async def _write(chat, drafts, model, task, instruction, data, temperature):
    # Этот ход никогда не входит в chat.turns, SSE, общую историю и снимки сравнения.
    turn = {"model": model, "steps": [], "preview": ""}
    experiment = Experiment(chat, turn, drafts, None)
    messages = [
        {"role": "system", "content": drafts.edition.prompts["core/lisa.md"] + "\n\n" + instruction},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ]
    token = model_context.experiment.set(experiment)
    try:
        answer = await llm.generate_json(task, messages, temperature)
    except LLMError as error:
        raise web.HTTPBadGateway(text=error.user_message) from None
    finally:
        model_context.experiment.reset(token)
    return answer["text"], turn["steps"]


def check_source(chat, number):
    # Пока модель писала, другое устройство могло подтвердить /leta или удалить чат.
    if not any(t["id"] == number for t in chat.turns):
        raise web.HTTPConflict(text="Исходный разговор уже удалён.")


async def diary(chat, drafts, model):
    async with chat.book_lock:
        pages = chat.history.pages(chat.uid)
        if not chat.diary_enabled:
            return "disabled"
        if chat.tasks:
            raise web.HTTPConflict(text="Дождись ответа Лизы и повтори /dnevnik.")
        turns = conversation(chat, pages[-1]["turn"] if pages else 0)
        if not turns:
            return "existing" if pages else "empty"
        settings = drafts.edition.lisa_diary
        prior = pages[-settings.memory:] if settings.memory else []
        data = {"today": datetime.now(MOSCOW).date().isoformat(), "conversation": turns, "pages": [
            dated({"created": p["created"], "text": p["text"][:PAGE_LIMIT]}) for p in prior
        ]}
        text, trace = await _write(chat, drafts, model, "lisa-diary", settings.prompt(), data, settings.temperature)
        number = turns[-1]["turn"]
        check_source(chat, number)
        if not chat.diary_enabled:
            return "disabled"
        page = {"turn": number, "created": now_ms(), "text": text}
        chat.history.add_page(chat.uid, page, trace)
        return "created"


async def tour(chat, drafts):
    async with chat.book_lock:
        items = collection(chat)
        if not items:
            raise ValueError("В коллекции пока нет экспонатов.")
        data = {"exhibits": [dated(item) for item in items]}
        text, trace = await _write(chat, drafts, chat.model, "collection-tour",
                                   original_prompt("diary/lisa-tour.md"), data, 0.8)
        check_source(chat, items[-1]["turn"])
        return {"text": text, "steps": trace}
