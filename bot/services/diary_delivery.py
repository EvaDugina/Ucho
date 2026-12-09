"""Один вечерний слот либо одна воскресная отправка владельцу."""
from __future__ import annotations

import json
import random
import re
from datetime import date, datetime, time, timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from .. import diary, llm, session, telegram_ids, userctx, vault
from ..atomic import atomic_write_json
from ..config import OWNER_TELEGRAM_ID, PROMPTS_DIR
from ..errors import LLMError

_completed_snapshot: tuple | None = None


def next_margin(day: date) -> str:
    choices = [day + timedelta(days=n) for n in range(4, 8)]
    return random.choice([candidate for candidate in choices if candidate.weekday() != 6]).isoformat()


async def margin(recent: list[str]) -> str:
    examples = (PROMPTS_DIR / "margins.md").read_text("utf-8").split("\n\n")[1:]
    guard = diary.QuoteCheck([*recent, *examples])
    for _ in range(2):
        data = await llm.diary_json("margins", {"recent": recent[-7:]}, route="margins")
        text = data.get("text")
        if not isinstance(text, str) or not 2 <= len(text.strip()) <= 240:
            continue
        if len(re.findall(r"[.!?…]+(?=\s|$)", text)) > 2 or "\n" in text or guard.copies(text):
            continue
        if not re.search(r"\b(ты|вы|тебе|тебя|вам|ответь|напиши|дневник)\b", text, re.I):
            return text.strip()
    raise LLMError("invalid margins reply")


async def dispatch(bot, *, now: datetime | None = None) -> None:
    now = (now or datetime.now(diary.MOSCOW)).astimezone(diary.MOSCOW)
    userctx.set_user(OWNER_TELEGRAM_ID)
    async with session.lock_for(OWNER_TELEGRAM_ID):
        path = userctx.user_root() / "_diary_delivery.json"
        if path.exists():
            state = json.loads(path.read_text("utf-8"))
        else:
            state = {"next_margin": next_margin(now.date()), "slots": {}}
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
                recent = [s["text"] for s in slots.values()
                          if s["kind"] == "margins" and s["status"] in {"sent", "sending"}]
                text, kind = await margin(recent[-7:]), "margins"
            slot = {"kind": kind, "text": text, "status": "ready", "observations": observations}
            slots[day] = slot
        # Telegram не даёт идемпотентного ключа. При неизвестном результате не дублируем отправку.
        old_date = state["next_margin"]
        if slot["kind"] == "margins":
            state["next_margin"] = next_margin(now.date())
        slot["telegram_bot_id"] = telegram_ids.current_bot_id()
        slot["status"] = "sending"
        atomic_write_json(path, state)
        try:
            sent = await bot.send_message(OWNER_TELEGRAM_ID, slot["text"])
        except (TelegramRetryAfter, TelegramBadRequest):
            slot["status"] = "ready"
            state["next_margin"] = old_date
            atomic_write_json(path, state)
            raise
        slot.update(status="sent", message_id=sent.message_id)
        atomic_write_json(path, state)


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
