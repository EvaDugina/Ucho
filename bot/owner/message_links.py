"""Выбор одного разрешённого сообщения по ссылке из Telegram."""
from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import parse_qs

from . import compose
from .compose import Unavailable

ACTIONS = {"link", "link_plain"}
PREFIX = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/", re.ASCII | re.IGNORECASE)
LINK = re.compile(
    PREFIX.pattern +
    r"(?:c/(?P<channel>[1-9][0-9]{0,12})|(?P<name>[a-z][a-z0-9_]{0,31}))/"
    r"(?:(?P<topic>[1-9][0-9]{0,9})/)?(?P<mid>[1-9][0-9]{0,9})"
    r"(?:\?(?P<query>(?:single|thread=[1-9][0-9]{0,9})(?:&(?:single|thread=[1-9][0-9]{0,9}))?))?",
    re.ASCII | re.IGNORECASE,
)
INVALID = "Нужна ссылка на одно сообщение Telegram. Скопируй её через «Копировать ссылку»."
OTHER = "Ссылка ведёт в другую беседу. Пришли ссылку из выбранной беседы."
MISSING = "Эта реплика недоступна. Нужен сохранённый текст участника с действующим согласием в этом режиме Лизы."


class InvalidLink(Unavailable):
    """Можно повторить ввод в том же черновике."""


def parse(text):
    match = LINK.fullmatch(text.strip())
    if not match:
        raise InvalidLink(INVALID)
    query = parse_qs((match["query"] or "").lower(), keep_blank_values=True)
    if any(len(values) != 1 for values in query.values()) or ("thread" in query and match["topic"]):
        raise InvalidLink(INVALID)
    topic = match["topic"] or query.get("thread", [None])[0]
    chat = -1_000_000_000_000 - int(match["channel"]) if match["channel"] else match["name"].casefold()
    return chat, int(match["mid"]), int(topic) if topic else None


async def resolve(publisher, item, text):
    chat, mid, topic = parse(text)
    runtime = publisher.runtime
    room = compose.group(runtime, item)
    if isinstance(chat, str):
        # Никогда не открываем присланный URL и не запрашиваем посторонний чат.
        try:
            info = await runtime.bot.get_chat(room.chat)
        except Exception as exc:
            raise InvalidLink("Не удалось проверить имя беседы. Попробуй ещё раз.") from exc
        names = [info.username, *(getattr(info, "active_usernames", None) or [])]
        if info.id != room.chat or chat not in {name.casefold() for name in names if name}:
            raise InvalidLink(OTHER)
    elif chat != room.chat:
        raise InvalidLink(OTHER)
    if hint := await publisher.history_access(item, refresh=False):
        raise Unavailable(hint)
    if not publisher.book.current(item) or not publisher.has(item, "generate"):
        raise Unavailable("Черновик недоступен.")
    if item.boundary is not None:
        compose.check(runtime, item, room)
    row = next((r for r in runtime.store.events(room) if mid in r["ids"]), None)
    if (not row or not row["uid"] or not row["text"] or row.get("wartime", False) != item.wartime
            or (topic is not None and topic != row["thread"])):
        raise InvalidLink(MISSING)
    refs = list(item.refs)
    extra = 0
    if not any(seq == row["seq"] for seq, _ in refs):
        extra = row["seq"]
        refs.extend(compose.current_refs(room, [row]))
        refs.sort()
    # Проверяем и адресата, и весь снимок до изменения рабочего черновика.
    candidate = replace(item, refs=refs, parent=mid, thread=row["thread"],
                        boundary=compose.boundary(runtime, room), captured=False)
    await compose.snapshot(runtime, candidate)
    if not publisher.book.current(item) or not publisher.has(item, "generate"):
        raise Unavailable("Черновик недоступен.")
    item.refs, item.extra_reply, item.boundary = refs, extra, candidate.boundary
    target = item.selection or item
    target.parent, target.thread = mid, row["thread"]
