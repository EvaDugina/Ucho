"""Единая отправка session-сообщений с обязательной raw-записью."""
from __future__ import annotations

import html

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)

from .. import formatting, model_context, request_runtime, session, session_log
from ..validation import safe_chat_html
from ..voice_config import TELEGRAM_VOICES
from . import reply_quote

DOMAIN_LABELS = {
    "ethics": "Этика",
    "aesthetics": "Эстетика",
    "politics": "Политика",
    "everyday": "Быт",
    "relationships": "Отношения",
    "identity": "Идентичность",
    "mortality": "Смерть",
    "nationality": "Национальность",
    "knowledge": "Знание",
    "work": "Труд",
}
TG_MSG_LIMIT = 4000


def pre_entity(text: str) -> MessageEntity:
    # Telegram считает длину рисунка в единицах UTF-16.
    return MessageEntity(type="pre", offset=0, length=len(text.encode("utf-16-le")) // 2)


def voice_buttons(mask: str) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=name, callback_data="voice:" + key)
               for key, name in TELEGRAM_VOICES.items() if key != mask]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 2] for i in range(0, len(buttons), 2)])


def format_q(q_num: int, domain: str = "", question_text: str = "") -> str:
    label = DOMAIN_LABELS.get(domain, domain or "на выбор")
    return f"Q{q_num} · <i>{html.escape(label)}</i>\n\n<code>{html.escape(question_text)}</code>"


def split_for_telegram(text: str, *, limit: int = TG_MSG_LIMIT, as_html: bool = False) -> list[str]:
    """Разрезаем исходник до экранирования, учитывая сущности HTML и пары UTF-16."""
    parts = []
    start = 0
    last_visible = len(text.rstrip()) - 1
    while start < len(text):
        end = start
        size = 0
        while end < len(text):
            char = text[end]
            width = 2 if ord(char) > 0xFFFF else len(html.escape(char)) if as_html else 1
            if size + width > limit:
                break
            size += width
            end += 1
        if end == start:
            raise ValueError("В сообщении нет места для текста.")
        if end < len(text):
            # По возможности оставляем абзац или слово целиком и избегаем пустого хвоста.
            if start < last_visible < end:
                end = last_visible
            lower = start + (end - start) * 3 // 4
            boundary = text.rfind("\n", lower, end)
            if boundary == -1:
                boundary = text.rfind(" ", lower, end)
            if boundary >= lower:
                end = boundary + 1
        parts.append(text[start:end])
        start = end
    return parts


async def send_group_part(bot, chat_id, text, *, parent=0, thread=0, keyboard=None, poem=False, entities=None,
                          quote=None, on_rejected=None):
    """Запись частей принадлежит журналу группы, личной сессии здесь нет."""
    return await reply_quote.send(
        bot, chat_id, text, parse_mode=None, reply_markup=keyboard, parent=parent, quote=quote,
        message_thread_id=thread or None, on_rejected=on_rejected,
        entities=[pre_entity(text)] if poem else formatting.telegram(entities or []),
        **formatting.link_options(entities),
    )


async def send_question(
    bot: Bot,
    chat_id: int,
    *,
    q_num: int,
    domain: str = "",
    text: str = "",
    suffix: str = "",
    plain: bool = False,
    reply_to_message_id: int | None = None,
    event_kind: str | None = None,
    metadata: dict | None = None,
    standalone: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    details = dict(metadata or {})
    poem = plain and details.get("mode") == "poem"
    overhead = 0 if plain else len(format_q(q_num, domain))
    ranges = details.get("entities", [])
    parts = split_for_telegram(text, limit=TG_MSG_LIMIT - overhead - len(suffix), as_html=not (poem or ranges))
    marks = list(formatting.per_part(parts, ranges))
    current = session.get()
    from . import private_delivery

    letter = (private_delivery.begin(bot, chat_id, parts, details, event_kind, q_num, reply_to_message_id)
              if standalone and current else None)
    delivered: list[Message] = []

    def omit_quote():
        details.pop("reply_quote", None)
        if letter:
            private_delivery.omit_quote(letter)

    # Самостоятельная запись не открывает следующий вопрос и не предлагает сменить голос.
    selectable = not standalone and plain and model_context.minimal() and details.get("answer_to")
    try:
        for i, part in enumerate(parts):
            if poem or ranges:
                body = part
            elif plain:
                body = safe_chat_html(part)
            elif not i:
                body = format_q(q_num, domain, part)
            else:
                body = f"<code>{html.escape(part)}</code>"
            if i == len(parts) - 1:
                body += suffix
            request_runtime.check()
            kwargs = {"parse_mode": "HTML"}
            if poem:
                kwargs.update(parse_mode=None, entities=[pre_entity(part)])
            elif ranges:
                kwargs.update(parse_mode=None, entities=formatting.telegram(marks[i]))
            if reply_markup and i == len(parts) - 1:
                kwargs["reply_markup"] = reply_markup
            elif selectable and i == len(parts) - 1:
                mask = details.get("variant") or details["voice"]["mask"]
                kwargs["reply_markup"] = voice_buttons(mask)
            quote = details.get("reply_quote") if not i else None
            delivered.append(await reply_quote.send(
                bot, chat_id, body, parent=reply_to_message_id if quote else None, quote=quote,
                on_rejected=omit_quote, **kwargs,
            ))
            if letter:
                private_delivery.confirm(letter, delivered[-1].message_id)
    finally:
        # Отмена и обрыв между частями не должны скрыть уже отправленные сообщения.
        if current is not None and delivered:
            complete = len(delivered) == len(parts)
            delivered_text = text if complete else "".join(parts[:len(delivered)])
            if letter:
                details["delivery_request"] = letter["request"]
            if not complete:
                details.pop("voice", None)
                details.pop("exhibit", None)
                details = formatting.prefix(details, delivered_text)
                details["partial"] = True
            session_log.append_required(
                session_id=current.id,
                role="assistant",
                kind=event_kind or ("reaction" if plain else "question"),
                text=delivered_text,
                at=getattr(delivered[0], "date", None),
                message_id=delivered[0].message_id,
                message_ids=[msg.message_id for msg in delivered],
                reply_to_message_id=reply_to_message_id if plain else None,
                q_num=q_num, domain=domain, metadata=details,
            )
            if complete:
                if active := model_context.experiment.get():
                    active.answer_recorded = True
                if letter:
                    request_runtime.current().recorded = letter["request"]
                session.voice_sent(details)
            if not standalone and (complete or not selectable):
                session.set_question(delivered_text, domain, q_num=q_num, metadata=details)
    return delivered[0]
