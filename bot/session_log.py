"""Append-only полный лог сообщений активной сессии.

`00_raw/sessions/<timestamp>_<uuid>.jsonl` — единственный источник истины: вопросы,
ответы, заметки и реакции.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import lisa_mode, telegram_ids, userctx
from .atomic import atomic_write_text, sync_directory
from .errors import VaultError

log = logging.getLogger(__name__)
_BAD_BYTE = re.compile("[\udc80-\udcff]")
SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
UUID_HEX_RE = re.compile(r"[0-9a-f]{32}")
SESSION_FILE_RE = re.compile(r"\d{8}T\d{6}_([0-9a-f]{32})")


def _sessions_dir() -> Path:
    return userctx.user_root() / "00_raw" / "sessions"


def _ts(value: object | None = None) -> str:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, str) and value:
        return value
    return datetime.now().isoformat(timespec="seconds")


def filename_uuid(session_id: str) -> str:
    """Стабильный UUID файла; исторические session_id внутри raw не меняются."""
    if UUID_HEX_RE.fullmatch(session_id):
        return session_id
    return uuid.uuid5(uuid.NAMESPACE_URL, f"ucho-session:{session_id}").hex


def filename_timestamp(value: object | None = None) -> str:
    """Сортируемая метка первого события: aware-время в UTC, naive как записано."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%S")


def timestamped_filename(session_id: str, first_at: object | None = None) -> str:
    return f"{filename_timestamp(first_at)}_{filename_uuid(session_id)}.jsonl"


def _session_file(directory: Path, session_id: str, first_at: object | None) -> Path:
    """Найти канонический timestamp_UUID файл существующей сессии."""
    suffix = f"_{filename_uuid(session_id)}.jsonl"
    matches = [
        path
        for path in directory.glob(f"*{suffix}")
        if SESSION_FILE_RE.fullmatch(path.stem)
    ]
    if len(matches) > 1:
        raise ValueError(f"multiple raw files for session_id={session_id!r}")
    path = matches[0] if matches else directory / timestamped_filename(session_id, first_at)
    if path.is_symlink():
        raise ValueError("raw session path is a symlink")
    return path


def append(
    *,
    session_id: str | None,
    role: str,
    kind: str,
    text: str,
    at: object | None = None,
    message_id: int | None = None,
    message_ids: list[int] | None = None,
    reply_to_message_id: int | None = None,
    q_num: int | None = None,
    domain: str | None = None,
    metadata: dict | None = None,
    required: bool = False,
) -> dict | None:
    """Дописать событие в сортируемый файл сессии."""
    if not session_id or not SESSION_ID_RE.fullmatch(session_id):
        if required:
            raise VaultError("session log append failed: unsafe session_id")
        return None
    try:
        d = _sessions_dir()
        d.mkdir(parents=True, exist_ok=True)
        timestamp = _ts(at)
        path = _session_file(d, session_id, timestamp)
        line_no = 0
        separator = ""
        if path.exists():
            content = path.read_bytes().decode("utf-8")
            lines = content.split("\n")
            line_no = sum(1 for line in lines if line.strip())
            # У последнего целого JSON может не быть LF. Проверяем хвост
            # до открытия на запись, разделитель дописываем вместе с событием.
            if tail := lines[-1]:
                if tail.strip():
                    last = json.loads(tail)
                    if not _readable_event(last) or last["session_id"] != session_id:
                        raise ValueError("invalid final session event")
                separator = "\n"
        telegram_mid = int(message_id) if message_id is not None else None
        entry = {
            "event_id": f"{session_id}:{line_no + 1:06d}",
            "ts": timestamp,
            "session_id": session_id,
            "role": role,
            "kind": kind,
            "telegram_bot_id": telegram_ids.current_bot_id(),
            "telegram_message_id": telegram_mid,
            "reply_to_message_id": (
                int(reply_to_message_id) if reply_to_message_id is not None else None
            ),
            "q_num": q_num,
            "text": text or "",
            "source": "telegram",
            "metadata": dict(metadata or {}),
        }
        if "wartime" not in entry["metadata"] and lisa_mode.current():
            entry["metadata"]["wartime"] = True
        if message_ids and len(message_ids) > 1:
            entry["telegram_message_ids"] = message_ids
        if domain is not None:
            entry["domain"] = domain
        with path.open("a", encoding="utf-8") as f:
            f.write(separator + json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if not line_no and required:
            sync_directory(d)
        try:
            _write_markdown_view(path)
        except Exception:
            log.exception("session Markdown view update failed: %s", path)
        return entry
    except Exception as exc:
        if required:
            raise VaultError(f"session log append failed for session_id={session_id!r}") from exc
        log.exception("session log append failed (non-fatal)")
        return None


def append_required(**kwargs) -> dict:
    """Дописать обязательное событие или поднять VaultError.

    Используется для канонических событий, без которых нельзя безопасно
    продолжать LLM-цикл: user-answer перед process и bot question/reaction,
    нужные для reply-resume/recovery.
    """
    event = append(**kwargs, required=True)
    if event is None:
        raise VaultError("session log append failed")
    return event


def _write_markdown_view(raw_path: Path) -> None:
    """Пересоздать читаемую страницу из канонического JSONL."""
    rows = []
    for line in raw_path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid session event")
        rows.append(row)
    parts = [
        f"# Разговор {raw_path.stem}",
        "",
        "> Автоматическое представление. Источник — одноимённый JSONL; правки этой страницы перезаписываются.",
        "",
    ]
    for row in rows:
        role = "Пользователь" if row.get("role") == "user" else "Яблонная"
        timestamp = str(row.get("ts") or "")
        kind = str(row.get("kind") or "")
        parts.extend([f"## {timestamp} · {role}", "", f"*{kind}*", ""])
        message = str(row.get("text") or "")
        parts.extend(f"> {line}" if line else ">" for line in message.splitlines() or [""])
        parts.append("")
    atomic_write_text(raw_path.with_suffix(".md"), "\n".join(parts).rstrip() + "\n", sync_parent=False)


def rebuild_views() -> int:
    """Восстановить Markdown-страницы всех сессий текущего пользователя."""
    count = 0
    for raw_path in sorted(_sessions_dir().glob("*.jsonl")):
        if raw_path.is_symlink():
            log.error("unsafe session log path: %s", raw_path)
            continue
        try:
            _write_markdown_view(raw_path)
            count += 1
        except (OSError, ValueError, TypeError):
            log.exception("session Markdown view rebuild failed: %s", raw_path)
    return count


def _readable_event(row):
    # Старые строки участвуют в сортировке, в поиске ответа и в группировке ходов.
    if not isinstance(row, dict) or not isinstance(row.get("metadata"), dict):
        return False
    if not all(isinstance(row.get(k), str) for k in ("event_id", "session_id", "kind", "role", "text")):
        return False
    if "telegram_message_ids" in row:
        ids = row["telegram_message_ids"]
        if (not isinstance(ids, list) or not ids
                or not all(type(mid) is int and mid > 0 for mid in ids)
                or len(set(ids)) != len(ids) or ids[0] != row.get("telegram_message_id")):
            return False
    if not isinstance(row.get("ts"), str):
        return False
    # Старые журналы содержат и числовые метки времени в виде строки.
    if not row["ts"].isascii() or not row["ts"].isdecimal():
        try:
            datetime.fromisoformat(row["ts"])
        except ValueError:
            return False
    meta = row["metadata"]
    reply = meta.get("reply")
    if reply is not None and (not isinstance(reply, dict) or reply.get("role") not in ("assistant", "user")
                              or not isinstance(reply.get("text"), str) or not reply["text"].strip()):
        return False
    question = meta.get("ask_event_id")
    if question is not None and (not isinstance(question, str) or not question.strip()
                                 or not reply or reply["role"] != "assistant"):
        return False
    return (all(meta.get(k) is None or isinstance(meta[k], str)
                for k in ("answer_to", "variant_of", "mode", "lisa_mask"))
            and all(n is None or type(n) is int for n in (meta.get("order"), row.get("telegram_message_id"))))


def iter_events(*, strict: bool = False, sessions: set[str] | None = None) -> list[dict]:
    """Все события текущего пользователя по порядку файлов/строк."""
    d = _sessions_dir()
    if not d.exists():
        return []
    if strict and d.is_symlink():
        raise ValueError("raw sessions directory is a symlink")
    out: list[dict] = []
    # У серии есть собственные ссылки. Не требуем целостности чужих сессий.
    suffixes = tuple(f"_{filename_uuid(sid)}.jsonl" for sid in sessions) if sessions else None
    for path in sorted(d.glob("*.jsonl")):
        if suffixes and not path.name.endswith(suffixes):
            continue
        if path.is_symlink():
            if strict:
                raise ValueError("raw session is a symlink")
            continue
        try:
            # Декодируем по физическим строкам. Оборванный UTF-8 в хвосте
            # старого файла не делает нечитаемой всю предыдущую переписку.
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                if strict:
                    raise
                content = path.read_bytes().decode("utf-8", errors="surrogateescape")
            for idx, line in enumerate(content.split("\n"), 1):
                if not line.strip():
                    continue
                try:
                    if _BAD_BYTE.search(line):
                        raise ValueError("invalid UTF-8")
                    row = json.loads(line)
                except (ValueError, RecursionError) as exc:
                    if strict:
                        raise ValueError("invalid raw line") from exc
                    log.warning("bad session log json in %s:%s", path, idx)
                    continue
                if strict and sessions and isinstance(row, dict):
                    sid = row.get("session_id")
                    if (not isinstance(sid, str) or sid not in sessions
                            or not path.name.endswith(f"_{filename_uuid(sid)}.jsonl")):
                        raise ValueError("session file does not match event")
                if not _readable_event(row):
                    if strict:
                        raise ValueError("invalid raw event")
                    continue
                out.append(row)
        except OSError:
            if strict:
                raise
            log.exception("failed to read session log %s", path)
    return out


def session_events(session_id: str | None) -> list[dict]:
    if not session_id:
        return []
    return [e for e in iter_events() if e.get("session_id") == session_id]


def find_event(event_id: str | None) -> dict | None:
    if not event_id:
        return None
    for e in iter_events():
        if e.get("event_id") == event_id:
            return e
    return None


def conversation(events: list[dict]) -> list[dict]:
    """Внутри одного хода видна последняя целиком доставленная реакция."""
    result = []
    positions = {}
    for event in events:
        details = event.get("metadata") or {}
        source = details.get("answer_to") if event.get("kind") == "reaction" else None
        if source:
            if details.get("partial"):
                continue
            if source in positions:
                result[positions[source]] = event
                continue
            positions[source] = len(result)
        result.append(event)
    return result


def transcript(
    session_id: str | None, *, max_chars: int = 24_000, before_answer: str | None = None,
) -> str:
    """LLM-friendly transcript из event-log сессии."""
    events = [e for e in conversation(session_events(session_id)) if e.get("role") in {"assistant", "user"}]
    if before_answer:
        # В конструкторе реакции сообщение и последняя реплика идут в отдельных полях.
        # Граница по ID сохраняет более ранние повторы того же текста.
        end = next((i for i, e in enumerate(events) if e["event_id"] == before_answer), 0)
        events = events[:end]
        for i in range(len(events) - 1, -1, -1):
            if events[i]["role"] == "assistant":
                del events[i]
                break
    if not events:
        return ""
    lines: list[str] = []
    for idx, e in enumerate(events):
        role = e.get("role")
        marker = ""
        if idx == len(events) - 1:
            marker = " [LAST_USER_MESSAGE]" if role == "user" else " [LAST_MESSAGE]"
        try:
            ts = datetime.fromisoformat(str(e.get("ts"))).strftime("%Y:%m:%d %H:%M")
        except ValueError:
            ts = datetime.now().strftime("%Y:%m:%d %H:%M")
        text = question_field_text(e) if role == "assistant" else (e.get("text") or "")
        lines.append(f"[{ts}] {role}{marker}: {text}")
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    marker = "[TRUNCATED_OLDER_SESSION_MESSAGES]\n"
    keep = max(0, max_chars - len(marker))
    tail = text[-keep:] if keep else ""
    if "\n" in tail:
        tail = tail.split("\n", 1)[1]
    return marker + tail


def latest_user_session_transcript(
    *,
    min_chars: int = 4,
    max_chars: int = 24_000,
) -> str:
    """История сессии последнего достаточно длинного сообщения пользователя."""
    candidates: list[tuple[float, int, dict]] = []
    for index, event in enumerate(iter_events()):
        text = str(event.get("text") or "").strip()
        if event.get("role") != "user" or len(text) < max(1, int(min_chars)):
            continue
        try:
            parsed = datetime.fromisoformat(str(event.get("ts")))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            timestamp = parsed.timestamp()
        except (TypeError, ValueError, OSError):
            timestamp = float("-inf")
        candidates.append((timestamp, index, event))
    if not candidates:
        return ""
    latest = max(candidates, key=lambda item: (item[0], item[1]))[2]
    return transcript(str(latest.get("session_id") or ""), max_chars=max_chars)
def message_ids(session_id: str | None = None) -> list[int]:
    ids: list[int] = []
    events = session_events(session_id) if session_id else iter_events()
    chat = telegram_ids.ChatMessages.current()
    for event in events:
        ids.extend(chat.message_ids(event))
    return ids


def find_session_by_message_id(message_id: int) -> str | None:
    mid = int(message_id)
    chat = telegram_ids.ChatMessages.current()
    for e in reversed(iter_events()):
        if mid in chat.message_ids(e):
            sid = e.get("session_id")
            return str(sid) if sid else None
    return None


def question_field_text(event: dict | None) -> str:
    """Текст вопроса или реакции, служащий якорем следующего ответа."""
    if not isinstance(event, dict):
        return ""
    return str(event.get("text") or "")
