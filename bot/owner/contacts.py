"""Имена для владельца. Связь между личкой и беседами собираем только в памяти."""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field

from aiogram.exceptions import TelegramAPIError

from .. import config, userctx
from ..atomic import atomic_write_json

CONTACTS = ("start", "message", "direct", "pebble", "command")
KINDS = ",".join("?" for _ in CONTACTS)
FILTERS = {"all": "Все", "other": "Без /start", "active": "Активные", "inactive": "Неактивные"}


@dataclass
class Person:
    sources: set[tuple[str, int]] = field(default_factory=set)
    started: tuple[int, int] | None = None
    last_action: tuple[int, int] = (0, 0)

    @property
    def status(self):
        if not self.started:
            return "other"
        return "active" if self.last_action > self.started else "inactive"


def _path(bot_id):
    home = userctx.user_root()
    path = home / ".ucho" / f"contact-{bot_id}.json"
    if any(p.is_symlink() for p in (path, path.parent, home)):
        raise ValueError("Недопустимый путь профиля")
    return path


def _read(book, uid, actor, chat):
    if chat:
        profile = book.runtime.store.read_contact(chat, actor)
    else:
        with userctx.user_scope(uid):
            path = _path(book.bot_id)
            profile = json.loads(path.read_text("utf-8")) if path.is_file() else None
    if (isinstance(profile, dict) and isinstance(profile.get("name"), str)
            and isinstance(profile.get("username"), str | None)
            and type(profile.get("at")) is int and type(profile.get("received")) is int):
        return profile


def remember(book, sender, actor, chat, at):
    previous = latest(book, sender.id, [(actor, chat)])
    if previous and previous["at"] > at:
        return
    name = " ".join(f"{sender.first_name} {getattr(sender, 'last_name', None) or ''}".split())[:80]
    # Отсутствующий username заменяет старый, иначе ссылка может вести к другому человеку.
    profile = dict(name=name, username=getattr(sender, "username", None), at=at, received=time.time_ns())
    if chat:
        book.runtime.store.write_contact(chat, actor, profile)
    else:
        with userctx.user_scope(sender.id):
            atomic_write_json(_path(book.bot_id), profile)


def roster(book):
    """По одной строке на ID. Файлы профилей читаем только для видимой страницы."""
    ids = book.people_map()
    users = defaultdict(Person)
    with book.db() as db:
        for actor, chat, kind, at, seq in db.execute(
            f"""SELECT actor,chat,kind,at,rowid FROM events WHERE own=0 AND kind IN ({KINDS})
                ORDER BY rowid""", CONTACTS
        ):
            uid = ids.get(actor)
            if not uid or uid == config.OWNER_TELEGRAM_ID:
                continue
            person = users[uid]
            person.sources.add((actor, chat))
            # Telegram даёт время до секунды. Уточняем порядок по журналу приёма.
            if kind == "start":
                person.started = (at, seq)
            else:
                person.last_action = max(person.last_action, (at, seq))
    return users


def latest(book, uid, sources):
    from .ledger import safe

    profiles = [safe(_read, book, uid, actor, chat) for actor, chat in sources]
    return max((p for p in profiles if p), key=lambda p: (p["at"], p["received"]), default=None)


def label(uid, profile):
    if not profile:
        return f"ID {uid}"
    handle = "@" + profile["username"] if profile.get("username") else ""
    return " · ".join(filter(None, (profile["name"], handle, f"ID {uid}")))


async def _lookup(bot, uid, sources, limit):
    # Время в очереди входит в лимит, чтобы старая страница не задерживала приём сообщений.
    try:
        async with asyncio.timeout(4), limit:
            for actor, chat in sorted(sources, key=lambda pair: bool(pair[1]))[:2]:
                try:
                    user = (await bot.get_chat_member(chat, uid)).user if chat else await bot.get_chat(uid)
                    if user.id == uid and user.first_name and not getattr(user, "is_bot", False):
                        return actor, chat, user
                except (TelegramAPIError, OSError, AttributeError, ValueError):
                    continue
    except TimeoutError:
        return None


async def fill_missing(bot, book, sources):
    from .ledger import safe

    missing = {uid: refs for uid, refs in sources.items() if not latest(book, uid, refs)}
    if not missing:
        return False
    limit = asyncio.Semaphore(3)
    results = await asyncio.gather(*(_lookup(bot, uid, refs, limit) for uid, refs in missing.items()))
    # Пока отвечал Telegram, человек мог отозвать согласие, удалить данные
    # или написать снова. Не возвращаем старый профиль поверх свежего.
    current = roster(book)
    for uid, result in zip(missing, results):
        if not result or uid not in current:
            continue
        actor, chat, user = result
        if (actor, chat) in current[uid].sources and not latest(book, uid, current[uid].sources):
            safe(remember, book, user, actor, chat, book.now())
    return True


async def alert_label(bot, book, key):
    # В очереди только ключ события. В том числе для уведомлений до обновления.
    with book.db() as db:
        row = db.execute("SELECT actor,chat FROM events WHERE key=?", (key.split(":", 1)[-1],)).fetchone()
    if row and (uid := book.people_map().get(row["actor"])):
        sources = [tuple(row)]
        await fill_missing(bot, book, {uid: sources})
        return label(uid, latest(book, uid, sources))
