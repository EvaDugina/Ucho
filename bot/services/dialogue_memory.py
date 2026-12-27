"""Контекст беседы и восстанавливаемый индекс. Полный текст живёт в журнале."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from hashlib import sha256

from .. import lisa_mode, llm, model_context, request_runtime, session_log, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..llm_schema import DIALOGUE_BATCH_SIZE, DialogueMemory
from . import apples

log = logging.getLogger(__name__)
RECENT_LIMIT = 12000
MEMORY_LIMIT = 5000
_slots = asyncio.Semaphore(2)
_QUESTION_CONTEXT = (
    "\nПоле question — предшествующий вопрос Лизы к человеку. Используй его для понимания "
    "краткого ответа user. Только сам человек может подтвердить факт о себе. "
    "Не принимай догадку из вопроса за факт, особенно при отрицании или смене темы."
)


def _turns(bot_id, *, before=None):
    # Сначала ограничиваем область чата. ID событий и номера сообщений не глобальны.
    wartime = lisa_mode.current()
    events = [e for e in session_log.iter_events() if e.get("telegram_bot_id") == bot_id
              and e["metadata"].get("wartime", False) == wartime]
    turns = {}
    for event in events:
        meta = event["metadata"]
        if meta.get("partial"):
            continue
        if meta.get("dialogue"):
            if event["role"] == "user" or event["kind"] == "greeting":
                turns[event["event_id"]] = [event]
            elif meta.get("answer_to") in turns:
                turns[meta["answer_to"]][1:] = [event]
        elif (event["role"] == "assistant" and meta.get("lisa_mask") in apples.MOODS
              and ((event["kind"] == "miniature" and meta.get("mode") in {"free", "weather", "poem"})
                   or _is_question(event))):
            root = meta.get("variant_of", event["event_id"])
            if root in turns:
                # Сохраняем позицию первоначальной записи при смене версии.
                original = turns[root][0]
                event = {**event, "metadata": {**meta, "order": _order(original)}}
            turns[root] = [event]
    ordered = sorted(turns, key=lambda key: _order(turns[key][0]))
    if before is not None:
        if before not in turns:
            return []
        ordered = ordered[:ordered.index(before)]
    return [turns[key] for key in ordered]


def _order(event):
    return event["metadata"].get("order") or event.get("telegram_message_id") or 0


def _is_question(event):
    return (event["kind"] == "question" and event["role"] == "assistant"
            and event["metadata"].get("mode") == "question" and not event["metadata"].get("partial"))


def question_for(bot_id, message_id=None):
    """Явная цитата выбирает конкретную версию. Без цитаты важен последний ход целиком."""
    if message_id is not None:
        wartime = lisa_mode.current()
        chat = telegram_ids.ChatMessages(bot_id, None)
        return next((e for e in reversed(session_log.iter_events())
                     if _is_question(e) and e["metadata"].get("wartime", False) == wartime
                     and message_id in chat.message_ids(e)), None)
    turns = _turns(bot_id)
    request = request_runtime.current()
    if request and request.bot_id == bot_id and not request.raw_event_id:
        request.prior_turns = turns
    if turns and _is_question(turns[-1][0]):
        return turns[-1][0]
    return None


def reply_for(bot_id, message_id):
    # Нужна именно процитированная версия, ещё до объединения вариантов.
    chat = telegram_ids.ChatMessages(bot_id, None)
    for event in reversed(session_log.iter_events()):
        if message_id in chat.message_ids(event):
            if event["role"] == "user" and (event["kind"] == "war" or event["text"].lstrip().startswith("/")):
                return None
            return {"role": event["role"], "text": event["text"]}


def greeting(bot_id, edition):
    questions = [s.strip() for s in edition.prompts[apples.GREETING].splitlines() if s.strip()]
    turns = _turns(bot_id)
    if not turns or len(questions) == 1:
        return questions[0]
    previous = next((t[0]["text"] for t in reversed(turns) if t[0]["kind"] == "greeting"), None)
    returning = questions[1:]
    if previous in returning:
        return returning[(returning.index(previous) + 1) % len(returning)]
    return returning[0]


def _path(bot_id, turn):
    folder = userctx.user_root()
    for name in ("02_personality", "dialogue", str(bot_id)):
        folder = folder / name
        if folder.is_symlink():
            raise OSError("Ссылка в пути индекса разговора")
    key = sha256(turn[0]["event_id"].encode()).hexdigest()
    path = folder / f"{key}.json"
    if path.is_symlink():
        raise OSError("Ссылка вместо индекса разговора")
    return path


def _question(turn):
    meta = turn[0]["metadata"]
    if meta.get("ask_event_id"):
        return meta["reply"]["text"]


def _pages(bot_id, turns, instruction):
    # Завершённая короткая порция не растёт при поступлении новых сообщений.
    # Даже при потере одной страницы сохраняем границы следующих целых страниц.
    rows = [t for t in turns if t[0]["role"] == "user"]
    ids = [t[0]["event_id"] for t in rows]
    paths = [_path(bot_id, turn) for turn in rows]
    start = 0
    while start < len(rows):
        path = paths[start]
        data = {}
        try:
            saved = json.loads(path.read_text("utf-8"))
            if isinstance(saved, dict) and isinstance(saved.get("events"), list):
                data = saved
        except (FileNotFoundError, ValueError):
            pass
        size = len(data.get("events", []))
        if not (0 < size <= DIALOGUE_BATCH_SIZE and ids[start:start+size] == data["events"]):
            size = 1
            while (size < DIALOGUE_BATCH_SIZE and start + size < len(rows)
                   and not paths[start + size].exists()):
                size += 1
        batch = rows[start:start+size]
        source = [[(e["event_id"], e["ts"], e["text"]) for e in t] for t in batch]
        # Старые ходы сохраняют прежние ключи индекса. Цитаты стихов или
        # дневника не превращаем в материал для извлечения фактов.
        for row, turn in zip(source, batch):
            if question := _question(turn):
                row.append(("question", turn[0]["metadata"]["ask_event_id"], question))
        prompt = instruction + (_QUESTION_CONTEXT if any(_question(t) for t in batch) else "")
        digest = sha256(json.dumps([prompt, source], ensure_ascii=False).encode()).hexdigest()
        items = None
        if data.get("source") == digest:
            try:
                items = DialogueMemory.model_validate(data).items
            except ValueError:
                pass
        yield path, digest, batch, items, prompt
        start += size


def _words(value):
    return {word[:5] for word in re.findall(r"[а-яёa-z0-9]+", value.casefold().replace("ё", "е"))
            if len(word) > 2}


def _recent(events):
    remaining = RECENT_LIMIT
    history = []
    for event in reversed(events):
        if remaining <= 0 or len(history) >= 20:
            break
        text = event["text"][-min(remaining, 3000):]
        history.append({"role": event["role"], "text": text})
        remaining -= len(text)
    return history[::-1]


def context(bot_id, event, edition, *, sources=("history", "memory"), before=None, reply=None, turns=None):
    if event:
        if event.get("telegram_bot_id") != bot_id:
            return {}
        before = event["event_id"]
        reply = event["metadata"].get("reply") or reply
        # Явный отказ от цитаты при приёме нельзя отменять поиском по ID.
        if not reply and "reply" not in event["metadata"] and event.get("reply_to_message_id"):
            reply = reply_for(bot_id, event["reply_to_message_id"])
    result = {"reply": reply} if reply else {}
    if not {"history", "memory"}.intersection(sources):
        return result
    if turns is None:
        turns = _turns(bot_id, before=before)
    history = _recent([e for t in turns for e in t]) if "history" in sources else []
    if history:
        result["history"] = history
    if "memory" not in sources:
        return result
    query = _words((event["text"] if event else "") + " " + (reply or {}).get("text", ""))
    related = _words(" ".join(r["text"] for r in history[-3:]))
    candidates = {}
    try:
        pages = list(_pages(bot_id, turns, edition.prompts[apples.MEMORY]))
    except OSError:
        return result
    for _, _, batch, items, _ in pages:
        if items is None:
            # Пока нет конспекта, старую реплику всё ещё можно найти по словам.
            for turn in batch:
                e = turn[0]
                if e["role"] == "user" and query & _words(e["text"]):
                    candidates[e["event_id"]] = (1, {"kind": "user", "detail": e["text"][:500]})
            continue
        for item in sorted(items, key=lambda it: it.turn):
            if item.turn >= len(batch):
                continue
            words = _words(" ".join([item.topic, item.detail, *item.keywords]))
            score = 4 * len(words & query) + len(words & related)
            key = ("fact", item.topic.casefold().strip()) if item.kind == "fact" else ("episode", len(candidates))
            # Новая формулировка вытесняет старую даже при слабом совпадении.
            candidates.pop(key, None)
            candidates[key] = (score, {"kind": item.kind, "topic": item.topic, "detail": item.detail,
                                       "date": batch[item.turn][0]["ts"][:10]})
    ranked = sorted(reversed(list(candidates.values())), key=lambda pair: -pair[0])
    memories, remaining = [], MEMORY_LIMIT
    for score, item in ranked:
        size = len(json.dumps(item, ensure_ascii=False))
        if size <= remaining and (score or item["kind"] == "fact" or not event and not query):
            memories.append(item)
            remaining -= size
        if len(memories) == 10:
            break
    if memories:
        result["memories"] = memories
    return result


async def refresh(bot_id, edition, *, turns=None):
    """Только по запросу пользователя, до выбора настроения. Raw остаётся первичным."""
    try:
        if turns is None:
            turns = _turns(bot_id)
        instruction = edition.prompts[apples.MEMORY]
        for path, digest, batch, cached, prompt in _pages(bot_id, turns, instruction):
            if cached is not None:
                continue
            rows = [{"turn": i, **{e["role"]: e["text"][:2000] for e in turn}}
                    for i, turn in enumerate(batch)]
            for row, turn in zip(rows, batch):
                if question := _question(turn):
                    row["question"] = question[-2000:]
            messages = [{"role": "system", "content": prompt},
                        {"role": "user", "content": json.dumps(rows, ensure_ascii=False)}]
            active = model_context.experiment.get()
            if active:
                active.apple_sections = {"Память разговора": prompt}
            async with _slots:
                request_runtime.check()
                output = await llm.generate_json("lisa_memory", messages, temperature=0.1)
            request_runtime.check()
            atomic_write_json(path, {"source": digest, "events": [t[0]["event_id"] for t in batch],
                                     "items": output["items"]})
        return True
    except Exception as exc:
        log.warning("Индекс беседы временно недоступен (%s)", type(exc).__name__)
        return False


async def collect(bot_id, event, edition, sources, before, reply, *, recover=False):
    request = request_runtime.current()
    turns = []
    if {"history", "memory"}.intersection(sources):
        if (request and request.bot_id == bot_id and request.prior_turns is not None and event
                and request.raw_event_id == before == event["event_id"] and not request.retry_event):
            turns = [t for t in request.prior_turns if _order(t[0]) < _order(event)]
        else:
            turns = _turns(bot_id, before=before)
    complete = True
    if "memory" in sources and not recover:
        complete = await refresh(bot_id, edition, turns=turns)
    data = context(bot_id, event, edition, sources=sources, before=before, reply=reply, turns=turns)
    return data, complete
