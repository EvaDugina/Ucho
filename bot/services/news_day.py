"""Суточный выпуск /news. Только планировщик читает сайты и составляет подборку."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from weakref import WeakValueDictionary

from .. import ratelimit, session_log, userctx
from ..atomic import atomic_write_json
from ..errors import LLMError
from . import war_news as news
from . import war_voice as voice

log = logging.getLogger(__name__)
_locks = WeakValueDictionary()
_active = set()


class Notice(news.Unreadable):
    """Причина отсутствия выпуска или повода, которую можно показать владельцу."""


class Unconfirmed(Notice):
    def __init__(self, row, sid):
        super().__init__("Удалось ли получить запись по этой новости?\n" + news.label(row))
        self.row, self.sid = row, sid


def issue_date(now=None):
    local = (now or datetime.now(news.MSK)).astimezone(news.MSK)
    return (local - timedelta(hours=6)).date() - timedelta(days=1)


def label(day):
    return day.strftime("%d.%m.%Y")


def folder(bot_id):
    home = userctx.system_root() / ".ucho"
    path = home / f"news-{int(bot_id)}"
    if home.is_symlink() or path.is_symlink():
        raise news.Unreadable
    return path


def path_for(bot_id, day):
    path = folder(bot_id) / f"{day.isoformat()}.json"
    if path.is_symlink():
        raise news.Unreadable
    return path


def load(bot_id, day):
    path = path_for(bot_id, day)
    try:
        doc = json.loads(path.read_text("utf-8"))
        if doc["day"] != day.isoformat() or doc["bot"] != bot_id:
            raise news.Unreadable
        return doc
    except FileNotFoundError:
        return dict(day=day.isoformat(), bot=bot_id, names=[], articles={}, selected=[], ready=False)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise news.Unreadable from exc


def save(doc):
    atomic_write_json(path_for(doc["bot"], date.fromisoformat(doc["day"])), doc)


def key(row):
    return sha256(row["url"].encode()).hexdigest()


def fingerprint(row):
    return sha256((row["title"] + "\n" + row["text"]).encode()).hexdigest()


def batches(rows):
    batch = []
    size = 0
    for row in rows:
        length = len(row["text"]) + len(row["title"])
        if batch and (len(batch) >= 20 or size + length > 48000):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += length
    if batch:
        yield batch


def unique(rows):
    seen = set()
    for row in sorted(rows, key=lambda x: (x["full"], len(x["text"])), reverse=True):
        text = news.clean(row["text"]).casefold()
        title = news.clean(row["title"]).casefold()
        if ("body", text) not in seen and ("title", title) not in seen:
            yield row
        seen.update({("body", text), ("title", title)})


async def gather(bot_id, now, start):
    docs = {}
    for offset in range((now.date() - start).days + 1):
        day = start + timedelta(days=offset)
        doc = load(bot_id, day)
        if not doc["ready"] and not doc.get("frozen"):
            docs[day] = doc
    # Между опросами короткой ленты важна граница самого раннего незакрытого дня.
    previous_poll = docs[start].get("poll", {})
    names, rows = await news.collect(now=now, since=datetime.combine(start, time.min, news.MSK),
                                     previous=previous_poll)

    gate = asyncio.Semaphore(3)

    async def fetch(row):
        published = news.timestamp(row["date"])
        doc = docs.get(published.astimezone(news.MSK).date()) if published else None
        if doc is None:
            return
        articles = doc["articles"]
        previous = articles.get(key(row))
        if previous and previous["signature"] == fingerprint(row):
            return
        async with gate:
            story = await news.story(row)
        if story:
            # Привязка к адресу из ленты сохраняется при переходах внутри сайта.
            articles[key(row)] = dict(story, signature=fingerprint(row), issue=doc["day"], id=key(row))
        else:
            doc["unreadable"] = True

    await asyncio.gather(*(fetch(row) for row in rows))
    for doc in docs.values():
        doc["names"] = list(dict.fromkeys([*doc["names"], *names]))
        doc.setdefault("poll", {}).update({name: now.isoformat() for name in names})
        doc["unavailable"] = not doc["names"]
        save(doc)


def exclude_paused(doc):
    """Лента могла быть отключена между сбором, порциями отбора и показом выпуска."""
    if news.PAUSED.isdisjoint(doc["names"]):
        return
    doc["names"] = [name for name in doc["names"] if name not in news.PAUSED]
    articles = doc["articles"]
    doc["articles"] = {i: row for i, row in articles.items() if row["source"] not in news.PAUSED}
    doc["selected"] = [i for i in doc["selected"] if i in doc["articles"]]
    if "cursor" in doc:
        # Сохраняем границу уже прочитанной части, даже если её длина изменилась.
        doc["cursor"] = sum(i in doc["articles"] for i in list(articles)[:doc["cursor"]])


async def prepare(doc):
    if doc["ready"]:
        return
    exclude_paused(doc)
    if not doc["names"]:
        raise Notice("Не удалось прочитать ленты.")
    if not doc.get("frozen"):
        doc["articles"] = {r["id"]: r for r in unique(doc["articles"].values())}
        doc["frozen"] = True
        save(doc)
    rows = list(doc["articles"].values())
    # После сбоя продолжаем с первой непрочитанной порции того же выпуска.
    for batch in batches(rows[doc.get("cursor", 0):]):
        earlier = [doc["articles"][i] for i in doc["selected"]]
        try:
            async with ratelimit.public(chat=("news", doc["bot"])):
                selected = await voice.morning(batch, earlier)
        except LLMError:
            doc["failed"] = True
            save(doc)
            raise
        doc["selected"].extend(r["id"] for r in selected)
        doc["cursor"] = doc.get("cursor", 0) + len(batch)
        save(doc)
    doc.update(ready=True, used=[], sending={}, failed=False)
    save(doc)


async def update(bot_id, now=None):
    """Повтор одного интервала и параллельный запуск при старте безопасны."""
    lock = _locks.setdefault(bot_id, asyncio.Lock())
    async with lock:
        now = (now or datetime.now(news.MSK)).astimezone(news.MSK)
        day = issue_date(now)
        root = folder(bot_id)
        for path in root.glob("????-??-??.json"):
            if re.fullmatch(r"\d{4}-\d\d-\d\d", path.stem) and path.stem < day.isoformat() and not path.is_symlink():
                path.unlink()
        issue = load(bot_id, day)
        today = load(bot_id, now.date())
        period = now.hour // 4
        frozen = issue.get("frozen")
        if not frozen or today.get("period") != period:
            start = day if not frozen else day + timedelta(days=1)
            await gather(bot_id, now, start)
            today = load(bot_id, now.date())
            if today["names"]:
                today["period"] = period
                save(today)
        if not issue["ready"]:
            await prepare(load(bot_id, day))


async def run(bot_id):
    # Долгий старт до шести может занять и сам момент срабатывания cron.
    while True:
        current = issue_date()
        try:
            await update(bot_id)
        except (LLMError, news.Unreadable, OSError, ValueError) as exc:
            log.warning("Не удалось подготовить выпуск /news (%s)", type(exc).__name__)
        if issue_date() == current:
            return


async def edition(bot_id, *, automatic=False):
    doc = load(bot_id, issue_date())
    # Уже выпущенную подборку фильтруем только для показа, сохраняя журнал доставок.
    exclude_paused(doc)
    if doc.get("unavailable"):
        raise Notice("Не удалось прочитать ленты. Можно прислать свой материал.")
    if not doc["names"]:
        raise Notice("Подборка пока недоступна. Ленты ещё не прочитаны.")
    if doc.get("unreadable") and not doc["articles"] and doc.get("frozen"):
        raise Notice("Не удалось прочитать статьи выпуска. Можно прислать свой материал.")
    if automatic and not doc["ready"]:
        if doc.get("failed"):
            raise Notice("Сбой утреннего отбора. Можно выбрать новость из списка или прислать свою.")
        if doc.get("frozen"):
            raise Notice("Утренний отбор ещё не завершён. Можно выбрать новость из списка.")
        raise Notice("Подборка ещё готовится.")
    if not doc.get("frozen"):
        raise Notice("Подборка ещё готовится.")
    if automatic and not doc["selected"]:
        raise voice.NoDetail
    rows = ([doc["articles"][i] for i in doc["selected"]] if automatic else list(doc["articles"].values()))
    rows.sort(key=lambda r: (news.human(r), news.timestamp(r["date"])), reverse=True)
    return doc["names"], rows


def check(row):
    if row.get("issue") != issue_date().isoformat():
        raise Notice("Уже вышла новая подборка. Открой /news заново.")


def reconcile(doc):
    # Только в личном контексте владельца. Между записью в журнал и отметкой
    # в выпуске процесс мог завершиться, а Telegram не даёт перечитать чат.
    pending = {sid: ident for ident, sid in doc["sending"].items() if (doc["bot"], ident) not in _active}
    if not pending:
        return
    for event in session_log.iter_events(strict=True, sessions=set(pending)):
        sid = event["session_id"]
        if event["role"] == "assistant" and event["kind"] == "war" and sid in pending:
            ident = pending.pop(sid)
            doc["sending"].pop(ident)
            doc["used"].append(ident)
            save(doc)
    if pending:
        sid, ident = next(iter(pending.items()))
        raise Unconfirmed(doc["articles"][ident], sid)


def resolve(bot_id, row, sid, received):
    check(row)
    if load(bot_id, issue_date())["sending"].get(row["id"]) != sid:
        raise Notice("Статус записи уже изменился.")
    delivery(bot_id, row, "sent" if received else "failed")


def available(bot_id, rows, book):
    check(rows[0])
    doc = load(bot_id, issue_date())
    reconcile(doc)
    busy = set(doc["used"]) | set(doc["sending"])
    if book:
        for item in book.items.values():
            row = item.war.get("material", {})
            if item.war.get("kind") != "auto" or row.get("issue") != doc["day"]:
                continue
            if item.war.get("first_mask"):
                busy.add(row["id"])
            elif item.text and row["id"] not in busy:
                # Перезапуск после сохранения черновика, до отметки об использовании.
                busy.add(row["id"])
                doc["used"].append(row["id"])
                save(doc)
    remaining = [r for r in rows if r["id"] not in busy and (bot_id, r["id"]) not in _active]
    if not remaining:
        if any(r["id"] not in doc["used"] for r in rows):
            raise Notice("Оставшиеся истории уже выбраны для других записей.")
        raise Notice("Все истории этой подборки уже использованы. Можно выбрать новость вручную.")
    return remaining


async def reserve(bot_id, rows, book):
    # Проверяем после ожидания лимита и до того, как отдать статью другой команде.
    choices = available(bot_id, rows, book)
    row, mask = await voice.occasion(choices)
    check(row)
    if row not in available(bot_id, rows, book):
        raise Notice("Эта история уже занята. Выбери другую.")
    _active.add((bot_id, row["id"]))
    return row, mask


def release(bot_id, row):
    _active.discard((bot_id, row["id"]))


def delivery(bot_id, row, status, sid=None):
    """После смены дня старая запись живёт в журнале или в черновике."""
    day = issue_date()
    if row.get("issue") != day.isoformat():
        return
    doc = load(bot_id, day)
    ident = row["id"]
    if status == "sending":
        doc["sending"][ident] = sid
    else:
        doc["sending"].pop(ident, None)
        if status == "sent" and ident not in doc["used"]:
            doc["used"].append(ident)
    save(doc)
