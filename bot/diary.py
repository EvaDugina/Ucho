"""Производный индекс дневника. Все операции записи вызываются под блокировкой владельца."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import communication, llm, request_runtime, session_log, userctx
from .atomic import atomic_write_json
from .errors import LLMError
from .services import about_service
from .validation import authored_text

MOSCOW = ZoneInfo("Europe/Moscow")
KINDS = {"состояние", "обстоятельство", "намерение", "действие", "способ", "результат", "открытая история"}
RELATIONS = {"повторение", "изменение", "от намерения к действию", "результат", "противоречие"}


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


def array(data: dict, key: str, maximum: int | None = None) -> list[dict]:
    items = data.get(key)
    if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
        raise LLMError(f"invalid diary field: {key}")
    if maximum is not None and len(items) > maximum:
        raise LLMError(f"too many diary items: {key}")
    return items


def words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


class QuoteCheck:
    """Учитываем пунктуацию, регистр, короткие целые фразы и фактически записанный текст."""

    def __init__(self, texts):
        self.phrases: set[tuple[str, ...]] = set()
        self.single: set[str] = set()
        for text in texts:
            tokens = words(text)
            self.phrases.update(zip(tokens, tokens[1:], tokens[2:]))
            for sentence in re.split(r'[.!?…\n«»"]+', text):
                short = words(sentence)
                if len(short) == 1:
                    self.single.add(short[0])
                if 2 <= len(short) <= 3:
                    self.phrases.add(short)

    def copies(self, text: str) -> bool:
        tokens = words(text)
        if any(len(w := words(s)) == 1 and w[0] in self.single for s in re.split(r'[.!?…\n«»"]+', text)):
            return True
        return any(tokens[i:i + n] in self.phrases
                   for i in range(len(tokens)) for n in (2, 3) if i + n <= len(tokens))


def _catalog(facts: list[dict]) -> list[dict]:
    by_story = defaultdict(list)
    for fact in facts:
        by_story[fact["story"]].append(fact)
    return [{"story": key, "topic": history[0]["topic"], "first": history[0]["detail"],
             "last": history[-1]["detail"]} for key, history in by_story.items()]


async def extract(event: dict, earlier: list[dict]) -> list[dict]:
    text = authored_text(event["text"], event.get("metadata"))
    if not text:
        return []
    raw = await llm.diary_json("diary-entry", {"date": event["ts"], "entry": text})
    facts = []
    for index, row in enumerate(array(raw, "facts", 7)):
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("topic", "detail", "quote", "kind")):
            raise LLMError("invalid diary fact")
        if row["kind"] not in KINDS or row["quote"] not in text or row["quote"] not in event["text"]:
            raise LLMError("unsupported diary fact")
        fact_id = f"{event['event_id']}/{index}"
        facts.append({"id": fact_id, "event": event["event_id"], "date": local_time(event["ts"]).isoformat(),
                      "story": fact_id, "relation": "начало", "kind": row["kind"], "topic": row["topic"][:150],
                      "detail": row["detail"][:600], "quote": row["quote"]})
    if not facts:
        return []
    matches = defaultdict(set)
    for page in chunks(_catalog(earlier)):
        valid = {item["story"] for item in page}
        result = await llm.diary_json("diary-links", {"new": facts, "stories": page})
        for link in array(result, "links", len(facts)):
            pos, story, relation = link.get("number"), link.get("story"), link.get("relation")
            if (type(pos) is not int or not 0 <= pos < len(facts) or not isinstance(story, str)
                    or story not in valid or not isinstance(relation, str) or relation not in RELATIONS):
                raise LLMError("invalid diary link")
            matches[pos].add((story, relation))
    for pos, options in matches.items():
        # При двух разных кандидатах оставляем самостоятельное наблюдение.
        if len(options) == 1:
            facts[pos]["story"], facts[pos]["relation"] = next(iter(options))
    return facts


async def index(rows: list[dict], limit: int | None = None) -> tuple[list[dict], bool]:
    """Возвращает подтверждённые факты и признак завершения всего диапазона."""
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
    return {k: v for k, v in fact.items() if k != "quote"}


async def mirror() -> str:
    rows = entries()
    await communication.refresh_for_report()
    facts, _ = await index(rows)
    _, profile, _ = await about_service.refresh_profile()
    if not rows and not profile:
        return "В дневнике пока нет записей для разбора."
    guard = QuoteCheck(e["text"] for e in rows)
    draft = ""
    pages = chunks([public_fact(fact) for fact in facts])
    # Даже при единственной записи без выделенных фактов явно обозначаем границы вывода.
    for page in pages if facts else [[]]:
        payload = {"total_entries": len(rows), "profile": profile, "previous": draft, "facts": page}
        for _ in range(2):
            result = await llm.diary_json("diary-mirror", payload, route="mirror")
            candidate = result.get("text")
            if (isinstance(candidate, str) and candidate.strip() and len(candidate) <= 9000
                    and "?" not in candidate and not guard.copies(candidate)):
                draft = candidate.strip()
                break
            payload["draft_to_rewrite"] = candidate[:9000] if isinstance(candidate, str) else ""
            payload["revision"] = "Перескажи своими словами, без встречных вопросов и дословных оборотов."
        else:
            raise LLMError("invalid mirror text", user_message="Не удалось собрать разбор без цитат. Попробуй /mirror ещё раз.")
    return draft


async def weekly(end: datetime, reported: list[dict]) -> list[dict]:
    rows = [row for row in entries() if local_time(row["ts"]) < end]
    await communication.refresh_for_report()
    facts, _ = await index(rows)
    start = end - timedelta(days=7)
    histories = defaultdict(list)
    for fact in facts:
        histories[fact["story"]].append(fact)
    guard = QuoteCheck(e["text"] for e in rows)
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
        for page in chunks([public_fact(f) for f in history]):
            refs = {f["id"]: f for f in [*page, *anchors]}
            payload = {"from": start.isoformat(), "until": end.isoformat(), "history": list(refs.values()),
                       "previous_observations": prior[-5:]}
            for _ in range(2):
                result = await llm.diary_json("diary-week", payload, route="mirror")
                candidates = array(result, "observations", 3)
                if "revision" in payload and not candidates:
                    raise LLMError("weekly rewrite dropped supported observation")
                accepted = []
                for item in candidates:
                    ids, text = item.get("sources"), item.get("text")
                    if not isinstance(ids, list) or not all(isinstance(i, str) and i in refs for i in ids):
                        raise LLMError("weekly sources missing")
                    dates = {refs[i]["date"][:10] for i in ids}
                    if len(dates) < 2 or not any(local_time(refs[i]["date"]) >= start for i in ids):
                        raise LLMError("weekly dates unsupported")
                    if (not isinstance(text, str) or not text.strip() or len(text) > 700
                            or "?" in text or guard.copies(text)):
                        payload["draft_to_rewrite"] = text[:700] if isinstance(text, str) else ""
                        break
                    if words(text) not in [words(s) for s in prior]:
                        accepted.append({"story": story, "sources": ids, "text": text.strip()})
                else:
                    break
                payload["revision"] = "Верни краткое наблюдение без вопросов и дословных фрагментов."
            else:
                raise LLMError("weekly text did not pass validation")
            if accepted:
                observations.append(accepted[0])
                break
        if len(observations) == 3:
            break
    return observations
