"""Санитизация принятого текста и динамического Telegram HTML."""
from __future__ import annotations

import html
import re
from difflib import SequenceMatcher

MAX_USER_TEXT = 10_000


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    head = value[:limit]
    space = head.rfind(" ", max(0, limit - 50))
    if space > 0:
        head = head[:space]
    return head.rstrip() + "…"


def safe_user_text(raw: str, limit: int = MAX_USER_TEXT) -> tuple[str, bool]:
    """Нормализовать текст, сохранив переносы, и вернуть флаг усечения."""
    if not raw:
        return "", False
    value = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(
        char
        for char in value
        if char in {"\n", "\t"} or (ord(char) >= 0x20 and ord(char) != 0x7F)
    )
    truncated = len(value) > limit
    return (_truncate(value, limit) if truncated else value).strip(), truncated


def safe_chat_html(text: str) -> str:
    """Экранировать динамический текст без изменения содержания."""
    return html.escape(text)


def authored_text(text: str, metadata: dict | None = None) -> str:
    """Отделить видимые цитаты и известный книжный фрагмент от слов автора."""
    excerpt = (metadata or {}).get("excerpt")
    if isinstance(excerpt, str) and excerpt:
        # Telegram может содержать лишь часть присланной книжной цитаты.
        tokens = list(re.finditer(r"\w+", text))
        source = re.findall(r"\w+", excerpt.casefold())
        matcher = SequenceMatcher(None, [m.group().casefold() for m in tokens], source, autojunk=False)
        for match in reversed(matcher.get_matching_blocks()):
            if match.size and (match.size >= 3 or match.size == len(tokens)):
                first, last = tokens[match.a], tokens[match.a + match.size - 1]
                text = text[:first.start()] + " " + text[last.end():]
    text = re.sub(r'«[^»]*»|“[^”]*”|"[^"\n]*"|^\s*>[^\n]*', " ", text, flags=re.MULTILINE)
    return text.strip() if re.search(r"\w", text) else ""
