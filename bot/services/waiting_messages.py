"""Находки Лизы на время генерации. В дневник они не попадают."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from contextlib import suppress
from functools import lru_cache

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from .. import request_runtime
from ..config import PROMPTS_DIR

log = logging.getLogger(__name__)
COLLECTION_SIZE = 300
API_TIMEOUT = 2.0
_decks: dict[tuple[int, int], tuple[list[int], int | None]] = {}


@lru_cache(maxsize=1)
def phrases() -> tuple[str, ...]:
    items = json.loads((PROMPTS_DIR / "diary" / "waiting-phrases.json").read_text("utf-8"))
    if not isinstance(items, list) or len(items) != COLLECTION_SIZE:
        raise ValueError(f"Ожидается {COLLECTION_SIZE} находок Лизы")
    for i, item in enumerate(items, 1):
        lines = item.split("\n") if isinstance(item, str) else []
        if len(lines) != 2 or not all(line.strip() for line in lines):
            raise ValueError(f"Находка №{i} должна состоять из двух непустых строк")
    if len(set(items)) != len(items):
        raise ValueError("В коллекции находок Лизы есть повторы")
    return tuple(items)


def next_delay() -> float:
    return random.uniform(0.5, 2.5)


def next_phrase(bot_id: int, uid: int) -> str:
    # Одна колода для всех настроений. Первую находку можно показать ещё до выбора маски.
    lines = phrases()
    key = (bot_id, uid)
    deck, previous = _decks.get(key, ([], None))
    if not deck:
        deck = list(range(len(lines)))
        random.shuffle(deck)
        if deck[-1] == previous:
            deck[0], deck[-1] = deck[-1], deck[0]
    value = deck.pop()
    _decks[key] = (deck, value)
    return lines[value]


async def cleanup(bot, uid: int, *, owner: str | None = None) -> bool:
    try:
        state = request_runtime.load_state()
        record = request_runtime.bot_state(state, bot.id)
        waiting = record.get("waiting")
        if not waiting:
            return True
        if owner is not None and waiting["request_id"] != owner:
            return False
        if waiting["chat_id"] != uid:
            return False
        try:
            async with asyncio.timeout(API_TIMEOUT):
                await bot.delete_message(chat_id=uid, message_id=waiting["message_id"])
        except TelegramBadRequest as exc:
            if "message to delete not found" not in str(exc).lower():
                raise
        # Повторно читать runtime: во время сетевого await мог прийти следующий запрос.
        state = request_runtime.load_state()
        record = request_runtime.bot_state(state, bot.id)
        if record.get("waiting") == waiting:
            record["waiting"] = None
            request_runtime.save_state(state)
        return True
    except Exception:
        log.warning("waiting message cleanup deferred uid=%s", uid, exc_info=True)
        return False


class WaitingMessage:
    def __init__(self, request: request_runtime.Request):
        self.request = request
        self.message_id: int | None = None
        self.task: asyncio.Task | None = None
        self.stopped = False

    async def start(self) -> None:
        r = self.request
        try:
            if not await cleanup(r.bot, r.uid):
                return
            request_runtime.check()
            text = next_phrase(r.bot_id, r.uid)
            async with asyncio.timeout(API_TIMEOUT):
                sent = await r.bot.send_message(r.uid, text, disable_notification=True, parse_mode=None)
            self.message_id = sent.message_id
            state = request_runtime.load_state()
            request_runtime.bot_state(state, r.bot_id)["waiting"] = {
                "request_id": r.id, "chat_id": r.uid, "message_id": self.message_id,
            }
            request_runtime.save_state(state)
            request_runtime.check()
            self.task = asyncio.create_task(self._animate())
        except Exception:
            log.warning("waiting message unavailable uid=%s", r.uid, exc_info=True)
            # Telegram мог ответить успешно, а запись служебного ID — отказать.
            # Пока ID есть в памяти, удаляем сообщение без зависимости от диска.
            if self.message_id is not None:
                with suppress(Exception):
                    async with asyncio.timeout(API_TIMEOUT):
                        await r.bot.delete_message(chat_id=r.uid, message_id=self.message_id)

    async def _animate(self) -> None:
        r = self.request
        retry_after = 0
        while True:
            await asyncio.sleep(max(next_delay(), retry_after))
            retry_after = 0
            request_runtime.check()
            try:
                async with asyncio.timeout(API_TIMEOUT):
                    await r.bot.edit_message_text(
                        text=next_phrase(r.bot_id, r.uid), chat_id=r.uid,
                        message_id=self.message_id, parse_mode=None,
                    )
            except TelegramRetryAfter as exc:
                retry_after = exc.retry_after
            except Exception:
                log.warning("waiting message editing stopped uid=%s", r.uid, exc_info=True)
                return

    async def stop(self) -> None:
        if self.stopped:
            return
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        await cleanup(self.request.bot, self.request.uid, owner=self.request.id)
        self.stopped = True
