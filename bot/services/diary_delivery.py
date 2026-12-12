"""Плановые отправки, миниатюры и отклики Лизы через образ места."""
from __future__ import annotations

import json
import random
from datetime import date, datetime, time, timedelta
from itertools import chain
from pathlib import Path
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from .. import diary, llm, request_runtime, session, telegram_ids, userctx, vault
from ..atomic import atomic_write_json
from ..config import OWNER_TELEGRAM_ID
from ..validation import authored_text
from .session_messages import split_for_telegram

_completed_snapshot: tuple | None = None


def next_margin(day: date) -> str:
    choices = [day + timedelta(days=n) for n in range(4, 8)]
    return random.choice([candidate for candidate in choices if candidate.weekday() != 6]).isoformat()


async def margin(recent: list[str]) -> str:
    data = await llm.diary_json("miniature", {"recent": [text[:1000] for text in recent[-7:]]})
    return data["text"]


def _load_state() -> tuple[Path, dict]:
    path = userctx.user_root() / "_diary_delivery.json"
    if path.exists():
        return path, json.loads(path.read_text("utf-8"))
    return path, {"slots": {}}


def _recent_margins(state: dict) -> list[str]:
    records = chain(state["slots"].items(), state.get("manual", {}).items())
    # У прежних плановых отправок известна только дата в ключе слота.
    history = sorted(
        (slot.get("sending_at", key), slot["text"]) for key, slot in records
        if slot["kind"] == "margins" and slot["status"] in {"sent", "sending"}
    )
    return [text for _, text in history[-7:]]


async def _send_slot(
    bot: Bot, uid: int, path: Path, state: dict, slot: dict, *, next_date: str | None = None,
) -> None:
    request_runtime.check()
    old_date = state.get("next_margin")
    if next_date is not None:
        state["next_margin"] = next_date
    bot_id = telegram_ids.current_bot_id()
    if slot.get("telegram_bot_id") != bot_id:
        # Номер части из чата прежнего бота не относится к новому чату.
        slot.pop("telegram_message_ids", None)
        slot.pop("message_id", None)
    # Telegram не даёт идемпотентного ключа. При неизвестном результате не дублируем отправку.
    slot.update(
        status="sending", telegram_bot_id=bot_id,
        sending_at=datetime.now(diary.MOSCOW).isoformat(),
    )
    atomic_write_json(path, state)
    ids = slot.setdefault("telegram_message_ids", [])
    parts = split_for_telegram(slot["text"])
    try:
        for part in parts[len(ids):]:
            request_runtime.check()
            sent = await bot.send_message(uid, part)
            ids.append(sent.message_id)
            slot["message_id"] = ids[0]
            atomic_write_json(path, state)
    except (TelegramRetryAfter, TelegramBadRequest):
        slot["status"] = "ready"
        if next_date is not None:
            state["next_margin"] = old_date
        atomic_write_json(path, state)
        raise
    slot["status"] = "sent"
    atomic_write_json(path, state)


async def body_reply() -> str:
    for entry in reversed(diary.entries()):
        text = authored_text(entry["text"], entry.get("metadata"))
        if text:
            return await llm.telo(text)
    return "Расскажи немного, как ты сейчас. Тогда я смогу прислушаться."


async def send_manual_reply(
    bot: Bot, uid: int, command_id: int, *, kind: Literal["margins", "telo", "mirror"],
) -> None:
    async with session.lock_for(uid):
        path, state = _load_state()
        # Один и тот же Telegram update может прийти повторно после перезапуска.
        key = f"{telegram_ids.current_bot_id()}:{command_id}"
        manual = state.setdefault("manual", {})
        slot = manual.get(key)
        if slot is None:
            await request_runtime.start_waiting()
            if kind == "mirror":
                text = await diary.mirror()
            elif kind == "telo":
                text = await body_reply()
            else:
                text = await margin(_recent_margins(state))
            request_runtime.check()
            slot = {"kind": kind, "text": text}
            manual[key] = slot
        elif slot["status"] in {"sent", "sending"}:
            return
        await request_runtime.finish_waiting()
        await _send_slot(bot, uid, path, state, slot)


async def dispatch(bot, *, now: datetime | None = None) -> None:
    now = (now or datetime.now(diary.MOSCOW)).astimezone(diary.MOSCOW)
    userctx.set_user(OWNER_TELEGRAM_ID)
    async with session.lock_for(OWNER_TELEGRAM_ID):
        path, state = _load_state()
        if "next_margin" not in state:
            state["next_margin"] = next_margin(now.date())
            atomic_write_json(path, state)
        day = now.date().isoformat()
        sunday = now.weekday() == 6
        slots = state["slots"]
        if sunday:
            if now.hour < 10:
                return
        elif now.hour < 19 or day < state["next_margin"]:
            return
        slot = slots.get(day, {})
        if slot.get("status") in {"sent", "sending"}:
            return
        if not slot:
            observations = []
            if sunday:
                end = datetime.combine(now.date(), time(10), diary.MOSCOW)
                reported = [item for s in slots.values() if s["status"] in {"sent", "sending"}
                            for item in s.get("observations", [])]
                observations = await diary.weekly(end, reported)
            if observations:
                text = "\n\n".join(item["text"] for item in observations)
                kind = "weekly"
            else:
                text, kind = await margin(_recent_margins(state)), "margins"
            slot = {"kind": kind, "text": text, "status": "ready", "observations": observations}
            slots[day] = slot
        next_date = next_margin(now.date()) if slot["kind"] == "margins" else None
        await _send_slot(bot, OWNER_TELEGRAM_ID, path, state, slot, next_date=next_date)


async def backfill() -> None:
    global _completed_snapshot
    userctx.set_user(OWNER_TELEGRAM_ID)
    async with session.lock_for(OWNER_TELEGRAM_ID):
        files = []
        for path in sorted(vault.sessions_dir().glob("*.jsonl")):
            stat = path.stat(follow_symlinks=False)
            files.append((path.name, stat.st_size, stat.st_mtime_ns))
        signature = (userctx.user_root(), tuple(files))
        if signature != _completed_snapshot:
            _, complete = await diary.index(diary.entries(), limit=4)
            if complete:
                _completed_snapshot = signature
