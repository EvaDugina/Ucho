"""Производный индекс дневника. Все операции записи вызываются под блокировкой владельца."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import communication, llm, request_runtime, session_log, userctx
from .atomic import atomic_write_json
from .services import about_service
from .validation import authored_text

MOSCOW = ZoneInfo("Europe/Moscow")


def local_time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(MOSCOW) if stamp.tzinfo else stamp.replace(tzinfo=MOSCOW)


def entries() -> list[dict]:
    rows = [event for event in session_log.iter_events(strict=True)
            if event.get("role") == "user" and event.get("kind") in {"note", "answer", "message"}
            and event["text"].strip() and not event["text"].lstrip().startswith("/")]
    return sorted(rows, key=lambda e: (local_time(e["ts"]), e["event_id"]))


def chunks(rows: list[dict], budget: int = 16000):
    group = []
    size = 0
    for row in rows:
        length = len(json.dumps(row, ensure_ascii=False))
        if group and size + length > budget:
            yield group
            group, size = [], 0
        group.append(row)
        size += length
    if group:
        yield group


def context_fact(fact: dict) -> dict:
    """Краткое представление для следующего запроса. Индекс хранит исходные поля."""
    return {**fact, "topic": fact["topic"][:150], "detail": fact["detail"][:600]}


def _catalog(facts: list[dict]) -> list[dict]:
    by_story = defaultdict(list)
    for fact in facts:
        by_story[fact["story"]].append(context_fact(fact))
    return [{"story": key, "topic": history[0]["topic"], "first": history[0]["detail"],
             "last": history[-1]["detail"]} for key, history in by_story.items()]


async def extract(event: dict, earlier: list[dict]) -> list[dict]:
    text = authored_text(event["text"], event.get("metadata"))
    if not text:
        return []
    raw = await llm.diary_json("diary-entry", {"date": event["ts"], "entry": text})
    facts = []
    for index, row in enumerate(raw["facts"]):
        fact_id = f"{event['event_id']}/{index}"
        facts.append({"id": fact_id, "event": event["event_id"], "date": local_time(event["ts"]).isoformat(),
                      "story": fact_id, "relation": "начало", **row})
    if not facts:
        return []
    by_id = {fact["id"]: fact for fact in facts}
    catalog = _catalog(earlier)
    # Номер относится к конкретной порции. Индекс массива задаёт приложение.
    for group in chunks([public_fact(f) for f in facts]):
        matches = defaultdict(set)
        for n, page in enumerate(chunks(catalog), 1):
            result = await llm.diary_json("diary-links", {"new": group, "stories": page}, page=n)
            for link in result["links"]:
                matches[link["number"]].add((link["story"], link["relation"]))
        for pos, item in enumerate(group):
            options = matches[pos]
            if len(options) == 1:
                by_id[item["id"]]["story"], by_id[item["id"]]["relation"] = next(iter(options))
    return facts


async def index(rows: list[dict], limit: int | None = None) -> tuple[list[dict], bool]:
    """Возвращает факты и признак завершения всего диапазона."""
    folder = userctx.user_root() / "02_personality" / "diary"
    if folder.is_symlink():
        raise ValueError("diary index directory is a symlink")
    previous = ""
    facts = []
    added = 0
    for event in rows:
        key = hashlib.sha256(event["event_id"].encode()).hexdigest()
        path = folder / f"{key}.json"
        # Вставка старой записи меняет весь последующий контекст связывания.
        source = json.dumps([previous, key, event["ts"], authored_text(event["text"], event.get("metadata"))],
                            ensure_ascii=False)
        previous = hashlib.sha256(source.encode()).hexdigest()
        if path.is_symlink():
            raise ValueError("diary index file is a symlink")
        saved = json.loads(path.read_text("utf-8")) if path.exists() else {}
        if saved.get("chain") != previous:
            if limit is not None and added >= limit:
                return facts, False
            saved = {"chain": previous, "facts": await extract(event, facts)}
            request_runtime.check()
            atomic_write_json(path, saved)
            added += 1
        facts.extend(saved["facts"])
        previous = hashlib.sha256((previous + json.dumps(saved["facts"], ensure_ascii=False)).encode()).hexdigest()
    return facts, True


def public_fact(fact: dict) -> dict:
    return {k: v for k, v in context_fact(fact).items() if k != "quote"}


async def mirror() -> str:
    rows = entries()
    await communication.refresh_for_report()
    facts, _ = await index(rows)
    _, profile, _ = await about_service.refresh_profile()
    if not rows and not profile:
        return "В дневнике пока нет записей для разбора."
    draft = ""
    pages = chunks([public_fact(fact) for fact in facts])
    for n, page in enumerate(pages if facts else [[]], 1):
        payload = {"total_entries": len(rows), "profile": profile[:24_000],
                   "previous": draft[:16_000], "facts": page}
        result = await llm.diary_json("diary-mirror", payload, page=n)
        draft = result["text"]
    return draft


async def weekly(end: datetime, reported: list[dict]) -> list[dict]:
    rows = [row for row in entries() if local_time(row["ts"]) < end]
    await communication.refresh_for_report()
    facts, _ = await index(rows)
    start = end - timedelta(days=7)
    histories = defaultdict(list)
    for fact in facts:
        histories[fact["story"]].append(fact)
    observations = []
    for story, history in sorted(histories.items(), key=lambda item: item[1][-1]["date"], reverse=True):
        fresh = [f for f in history if local_time(f["date"]) >= start]
        if not fresh or len({f["date"][:10] for f in history}) < 2:
            continue
        prior = [item["text"] for item in reported if item["story"] == story]
        if prior and all(f["relation"] in {"начало", "повторение"} for f in fresh):
            continue
        # В больших историях сравниваем каждую порцию с недавними свидетельствами.
        anchors = [public_fact(f) for f in fresh[-3:]]
        for n, page in enumerate(chunks([public_fact(f) for f in history]), 1):
            refs = {f["id"]: f for f in [*page, *anchors]}
            payload = {"from": start.isoformat(), "until": end.isoformat(), "history": list(refs.values()),
                       "previous_observations": [text[:700] for text in prior[-5:]],
                       "remaining": 3 - len(observations)}
            result = await llm.diary_json("diary-week", payload, page=n)
            if result["observations"]:
                observations.extend({"story": story, **item} for item in result["observations"])
                break
        if len(observations) >= 3:
            break
    return observations
