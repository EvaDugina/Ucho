"""Находки Лизы на время генерации. В дневник они не попадают."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from functools import lru_cache
from uuid import uuid4

from aiogram.exceptions import TelegramBadRequest, TelegramNotFound, TelegramRetryAfter
from aiogram.types import MessageEntity

from .. import request_runtime
from ..config import PROMPTS_DIR
from ..repositories.request_state import waiting_entries
from .session_messages import pre_entity

log = logging.getLogger(__name__)
SIZES = {"common": 270, "reaction": 90, "free": 90, "weather": 90, "poem": 90}
EXTENSIONS = {"txt", "doc", "pdf", "jpg", "png", "gif", "mp3", "mp4", "zip", "exe", "xlsx"}
API_TIMEOUT = 2.0
_decks: dict[tuple[int, int, str], tuple[list[int], int | None]] = {}


def _length(text: str) -> int:
    # Смещения Telegram заданы в кодовых единицах UTF-16.
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Finding:
    kind: str
    text: str
    form: str = "terminal"

    def rich(self):
        title, caption = self.text.split("\n")
        return {"blocks": [{"type": "details", "summary": title,
                            "blocks": [{"type": "paragraph", "text": caption}]}]}

    def terminal_text(self) -> str:
        return self.text.replace("\n", "\n> ", 1)

    def render(self, chat_id: int, form=None) -> tuple[str, list[MessageEntity]]:
        if (form or self.form) == "spoiler":
            title, caption = self.text.split("\n")
            stem = caption.rsplit(".", 1)[0] or caption
            # Первую часть названия видно до раскрытия.
            head = stem[:len(stem) // 2]
            return self.text, [
                MessageEntity(type="code", offset=0, length=_length(title)),
                MessageEntity(type="spoiler", offset=_length(title + "\n" + head),
                              length=_length(stem[len(head):])),
            ]
        if chat_id > 0:
            text = self.terminal_text()
            return text, [pre_entity(text)]

        # Групповые сообщения сохраняют прежнюю разметку.
        title, caption = self.text.split("\n")
        size = _length(title)
        return self.text, [
            MessageEntity(type="code", offset=0, length=size),
            MessageEntity(type="italic" if self.kind == "system" else "code",
                          offset=size + 1, length=_length(caption)),
        ]


def _validate(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or "\t" in text or "\r" in text:
        raise ValueError("Нужен текст с отступами из пробелов")
    lines = text.split("\n")
    if len(lines) != 2 or not all(line.strip() for line in lines):
        raise ValueError("Нужны две непустые строки")
    if not re.fullmatch(r"C:\\ЛИЗА\\(?:[^.\\/\s][^.\\/]*\\)+", lines[0]):
        raise ValueError("На первой строке нужен только путь к папке внутри C:\\ЛИЗА\\ с завершающим слешем")
    if set(re.findall(r"\.([a-zA-Z0-9]+)\b", text)) - EXTENSIONS:
        raise ValueError("Незнакомое расширение файла")


@lru_cache(maxsize=1)
def catalog() -> dict[str, tuple[Finding, ...]]:
    items = json.loads((PROMPTS_DIR / "diary" / "waiting-phrases.json").read_text("utf-8"))
    if not isinstance(items, dict) or items.keys() != SIZES.keys():
        raise ValueError("Ожидается общий архив и четыре тематических набора")
    seen = set()
    result = {}
    for mode, size in SIZES.items():
        groups = items[mode]
        if not isinstance(groups, dict) or groups.keys() != {"files", "system"}:
            raise ValueError(f"{mode}: нужны имена файлов и сообщения системы")
        finds = []
        for kind, texts in groups.items():
            if not isinstance(texts, list) or not texts:
                raise ValueError(f"{mode}/{kind}: нужен список находок")
            for i, text in enumerate(texts, 1):
                try:
                    _validate(text)
                    if text in seen:
                        raise ValueError("Повтор находки")
                except ValueError as exc:
                    raise ValueError(f"{mode}/{kind} №{i}: {exc}") from exc
                seen.add(text)
                finds.append(Finding(kind, text))
        if len(finds) != size:
            raise ValueError(f"{mode}: нужно {size} находок")
        result[mode] = tuple(finds)
    return result


async def generate_finding() -> Finding:
    """Только для /waiting. Обычное ожидание не обращается к модели."""
    from .. import llm
    from . import apples, wartime

    edition = apples.active_edition()
    instruction = (PROMPTS_DIR / "diary" / "waiting.md").read_text("utf-8").strip()
    key, (name, hint, _) = random.choice(tuple(edition.moods.items()))
    if edition._wartime:
        hint = wartime.HINTS.get(key, hint)
    result = await llm.generate_json("lisa_waiting", [
        {"role": "system", "content": edition.prompts["core/lisa.md"].strip() + "\n\n" + instruction},
        {"role": "user", "content": json.dumps({"mood": f"{name}. {hint}"}, ensure_ascii=False)},
    ], temperature=1.0)
    path = "\\".join(result["folders"])
    return Finding("files", f"C:\\ЛИЗА\\{path}\\\n{result['filename']}", result.get("form", "terminal"))


def unsupported(exc):
    detail = exc.message.lower()
    if isinstance(exc, TelegramNotFound):
        return detail in {"not found", "method not found", "not found: method not found"}
    return any(word in detail for word in ("rich message", "rich_message", "rich block",
                                           "method not found", "unsupported block"))


async def typing(bot, uid):
    while True:
        delay = 4
        try:
            async with asyncio.timeout(API_TIMEOUT):
                await bot.send_chat_action(chat_id=uid, action="typing")
        except TelegramRetryAfter as exc:
            delay = max(delay, exc.retry_after)
        except Exception:
            # Краткий сбой статуса не останавливает смену находок.
            log.debug("typing unavailable uid=%s", uid, exc_info=True)
        await asyncio.sleep(delay)


@asynccontextmanager
async def while_writing(bot, uid, mode="common", *, queue=None):
    """У /send, /news и /waiting собственные задачи, независимые от разговора."""
    waiting = WaitingMessage(request_runtime.Request(bot, uid, bot.id, uuid4().hex), mode)
    # Встаём в очередь сразу, чтобы скорость отправки блока не меняла
    # порядок ответов. Пока предыдущий ответ занят, свой блок уже виден.
    started = asyncio.create_task(waiting.start()) if queue is not None else None
    try:
        async with queue if queue is not None else nullcontext():
            await (started if started is not None else waiting.start())
            yield waiting
    finally:
        if started is not None and not started.done():
            started.cancel()
            await asyncio.gather(started, return_exceptions=True)
        await waiting.stop()


def next_delay() -> float:
    return random.uniform(0.5, 2.5)


def next_finding(bot_id: int, uid: int, mode: str) -> Finding:
    # Общий круг продолжается при смене команды.
    source = mode if mode in SIZES and mode != "common" and random.random() < 0.6 else "common"
    lines = catalog()[source]
    key = (bot_id, uid, source)
    deck, previous = _decks.get(key, ([], None))
    if not deck:
        deck = list(range(len(lines)))
        random.shuffle(deck)
        if deck[-1] == previous:
            deck[0], deck[-1] = deck[-1], deck[0]
    value = deck.pop()
    _decks[key] = (deck, value)
    return lines[value]


# Запись на диске переживает остановку процесса. Только живые блоки
# пропускаем при повторной очистке в том же чате.
_live: set[tuple[int, int, int]] = set()


async def _delete(bot, uid: int, message_id: int) -> None:
    try:
        try:
            async with asyncio.timeout(API_TIMEOUT):
                await bot.delete_message(chat_id=uid, message_id=message_id)
        except TelegramBadRequest as exc:
            if "message to delete not found" not in str(exc).lower():
                raise
        # Во время сетевого await могла начаться независимая генерация.
        state = request_runtime.load_state()
        record = request_runtime.bot_state(state, bot.id)
        entries = waiting_entries(record, uid)
        remaining = [e for e in entries if e["message_id"] != message_id]
        if len(remaining) != len(entries):
            record["waiting"] = remaining or None
            request_runtime.save_state(state, sync_parent=False)
    except Exception:
        log.warning("waiting message cleanup deferred uid=%s", uid, exc_info=True)


async def cleanup(bot, uid: int) -> None:
    try:
        record = request_runtime.bot_state(request_runtime.load_state(), bot.id)
        # Весь хвост неудачных удалений имеет один общий лимит времени.
        async with asyncio.timeout(API_TIMEOUT):
            for entry in waiting_entries(record, uid):
                mid = entry["message_id"]
                if (bot.id, uid, mid) not in _live:
                    await _delete(bot, uid, mid)
    except Exception:
        log.warning("waiting journal unavailable uid=%s", uid, exc_info=True)


async def _complete(operation):
    # Telegram может уже принять sendMessage. При отмене дожидаемся ID
    # в пределах сетевого таймаута, чтобы убрать и этот блок.
    task = asyncio.create_task(operation)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class WaitingMessage:
    def __init__(self, request: request_runtime.Request, mode: str = "common"):
        self.request = request
        self.mode = mode
        self.message_id: int | None = None
        self.task: asyncio.Task | None = None
        self.typing_task: asyncio.Task | None = None
        self.stopped = False
        self.kind = "files"

    async def start(self) -> None:
        r = self.request
        try:
            await cleanup(r.bot, r.uid)
            request_runtime.check()
            finding = next_finding(r.bot_id, r.uid, self.mode)
            try:
                await _complete(self._send(finding))
            except TelegramRetryAfter as exc:
                self.task = asyncio.create_task(self._animate(finding, exc.retry_after))
            else:
                self.task = asyncio.create_task(self._animate())
        except Exception:
            log.warning("waiting message unavailable uid=%s", r.uid, exc_info=True)
        # Новое сообщение сбрасывает статус Telegram, поэтому включаем его
        # сразу после отправки блока, даже если сам блок показать не удалось.
        request_runtime.check()
        self.typing_task = asyncio.create_task(typing(r.bot, r.uid))
        await asyncio.sleep(0)

    async def _edit(self, message_id: int, finding: Finding) -> None:
        r = self.request
        self.kind = finding.kind
        text, entities = finding.render(r.uid)
        async with asyncio.timeout(API_TIMEOUT):
            await r.bot.edit_message_text(
                text=text, entities=entities, chat_id=r.uid,
                message_id=message_id, parse_mode=None,
            )

    async def _send(self, finding: Finding) -> None:
        r = self.request
        self.kind = finding.kind
        text, entities = finding.render(r.uid)
        async with asyncio.timeout(API_TIMEOUT):
            sent = await r.bot.send_message(
                r.uid, text, entities=entities, disable_notification=True, parse_mode=None,
            )
        self.message_id = sent.message_id
        _live.add((r.bot_id, r.uid, self.message_id))
        state = request_runtime.load_state()
        record = request_runtime.bot_state(state, r.bot_id)
        record["waiting"] = [*waiting_entries(record, r.uid),
                             {"request_id": r.id, "chat_id": r.uid, "message_id": self.message_id}]
        request_runtime.save_state(state, sync_parent=False)

    async def _animate(self, pending: Finding | None = None, delay: float | None = None) -> None:
        r = self.request
        while True:
            await asyncio.sleep(next_delay() if delay is None else delay)
            request_runtime.check()
            pending = pending or next_finding(r.bot_id, r.uid, self.mode)
            try:
                if self.message_id is None:
                    await _complete(self._send(pending))
                else:
                    await self._edit(self.message_id, pending)
                pending = delay = None
            except TelegramRetryAfter as exc:
                # Повторяем отклонённую находку, не расходуя остаток колоды.
                delay = exc.retry_after
            except Exception:
                log.warning("waiting message updates stopped uid=%s", r.uid, exc_info=True)
                return

    async def stop(self) -> None:
        if not self.stopped:
            await _complete(self._stop())

    async def _stop(self) -> None:
        tasks = [t for t in (self.task, self.typing_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.message_id is not None:
            r = self.request
            try:
                await _delete(r.bot, r.uid, self.message_id)
            finally:
                _live.discard((r.bot_id, r.uid, self.message_id))
        self.stopped = True
