"""Краткие правила общения, выведенные из новых raw-сообщений пользователя."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import request_runtime, session_log, userctx
from .atomic import atomic_write_json, atomic_write_text
from .config import DAILY_TZ

log = logging.getLogger(__name__)

MAX_MARKDOWN_BYTES = 4096
MAX_INPUT_CHARS = 12_000
MAX_RULES = 12
MAX_RULE_CHARS = 220
VERSION_RE = re.compile(r"общение_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6}\.md")


def directory() -> Path:
    return userctx.user_root() / "02_personality" / "communication"


def _state_path() -> Path:
    return directory() / "_state.json"


def _latest_path() -> Path | None:
    folder = directory()
    if folder.is_symlink():
        raise ValueError("communication directory is a symlink")
    paths = sorted(path for path in folder.glob("общение_*.md") if VERSION_RE.fullmatch(path.name))
    if not paths:
        return None
    if paths[-1].is_symlink():
        raise ValueError("communication version is a symlink")
    return paths[-1]


def current_guidance() -> str:
    path = _latest_path()
    return path.read_text(encoding="utf-8") if path else ""


def _load_cursor() -> dict[str, int]:
    path = _state_path()
    if path.is_symlink():
        raise ValueError("communication state is a symlink")
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    cursor = data.get("cursor") if isinstance(data, dict) else None
    if not isinstance(cursor, dict) or any(
        not isinstance(key, str) or not isinstance(value, int) or value < 0
        for key, value in cursor.items()
    ):
        raise ValueError("invalid communication cursor")
    return cursor


def _new_messages(cursor: dict[str, int]) -> tuple[list[str], dict[str, int]]:
    """Считать новые user-строки строго: повреждённый raw нельзя отмечать изученным."""
    rows: list[str] = []
    updated = dict(cursor)
    folder = session_log._sessions_dir()
    if folder.is_symlink():
        raise ValueError("raw sessions directory is a symlink")
    for path in sorted(folder.glob("*.jsonl")):
        if path.is_symlink():
            raise ValueError("raw session is a symlink")
        previous_bot = ""
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("invalid raw session event")
            role = event.get("role")
            text = str(event.get("text") or "").strip()
            if role == "assistant" and text:
                previous_bot = text
            if role != "user" or not text or line_no <= cursor.get(path.name, 0):
                continue
            context = f"Предыдущая реплика бота: {previous_bot[:1000]}\n" if previous_bot else ""
            rows.append(f"Сессия {path.stem}, сообщение {line_no}:\n{context}Пользователь: {text}\n")
            updated[path.name] = line_no
    return rows, updated


def _chunks(rows: list[str]) -> list[str]:
    chunks: list[str] = []
    current = ""
    for row in rows:
        while row:
            available = MAX_INPUT_CHARS - len(current)
            if available == 0:
                chunks.append(current)
                current = ""
                available = MAX_INPUT_CHARS
            part, row = row[:available], row[available:]
            current += part
    if current:
        chunks.append(current)
    return chunks


def _content(rules: list[str], now: datetime) -> str:
    header = f"# Как общаться с человеком\n\nОбновлено: {now:%Y-%m-%d %H:%M} ({DAILY_TZ})\n\n"
    cleaned = [" ".join(rule.split()).lstrip("-* ")[:MAX_RULE_CHARS] for rule in rules[:MAX_RULES]]
    cleaned = [rule for rule in cleaned if rule]
    if not cleaned:
        return header + "Пока нет подтверждённых предпочтений в общении.\n"
    content = header
    for rule in cleaned:
        line = f"- {rule}\n"
        if len((content + line).encode("utf-8")) > MAX_MARKDOWN_BYTES:
            break
        content += line
    if len(content.encode("utf-8")) > MAX_MARKDOWN_BYTES:
        raise ValueError("communication profile exceeds size limit")
    return content


def _rules_from_content(content: str) -> list[str]:
    return [line[2:].strip() for line in content.splitlines() if line.startswith("- ")]


async def refresh_for_report(*, rebuild_all: bool = False) -> str:
    """Перед разбором учесть все новые user-сообщения и сохранить версию."""
    from .llm import synthesize_communication, validate_communication_rules

    previous = "" if rebuild_all else current_guidance()
    cursor = _load_cursor()
    if rebuild_all or not previous:
        cursor = {}
    rows, updated = _new_messages(cursor)
    rules: list[str] = []
    guidance = previous
    if rows:
        for chunk in _chunks(rows):
            rules = await synthesize_communication(guidance, chunk)
            guidance = _content(rules, datetime.now(ZoneInfo(DAILY_TZ)))
    elif previous:
        rules = _rules_from_content(previous)
        if not rules:
            return previous
    if rules:
        checked_rules = await validate_communication_rules(rules)
        if not rows and checked_rules == rules:
            return previous
        rules = checked_rules
    now = datetime.now(ZoneInfo(DAILY_TZ))
    request_runtime.check()
    content = _content(rules, now)
    folder = directory()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"общение_{now:%Y-%m-%d_%H-%M-%S-%f}.md"
    atomic_write_text(path, content)
    atomic_write_json(_state_path(), {"version": 1, "cursor": updated})
    log.info("communication profile updated uid=%s version=%s messages=%s", userctx.current_uid(), path.name, len(rows))
    return content
