"""Telegram получает фрагмент текущего обращения. Адрес и разметку выбирает код."""
from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ReplyParameters

from .. import formatting


def source(message, text):
    """Нормализация личного ввода иногда сдвигает начало строки относительно Telegram."""
    raw = message.text
    if raw.strip() != text and raw != text:
        return {"normalized": True}
    result = {}
    if raw != text:
        result["prefix"] = formatting.units(raw[:raw.index(text)])
    marks = [e.model_dump(exclude_none=True) for e in message.entities or () if e.type in formatting.QUOTE_STYLES]
    if marks:
        result["entities"] = marks
    return result


def select(fragment, text, source=None):
    source = source or {}
    if not fragment or source.get("normalized"):
        return None
    part = formatting.Fragment.model_validate(fragment)
    index = part.start(text)
    if index is None or len(part.text) > 1024:
        return None
    offset = source.get("prefix", 0) + formatting.units(text[:index])
    size = formatting.units(part.text)
    fields = {"quote": part.text, "quote_position": offset}
    marks = []
    for mark in source.get("entities", []):
        left = max(offset, mark["offset"])
        right = min(offset + size, mark["offset"] + mark["length"])
        if left < right:
            marks.append(dict(mark, offset=left - offset, length=right - left))
    if marks:
        fields["quote_entities"] = marks
    return fields


async def send(bot, chat_id, text, *, parent, quote, on_rejected=None, **kwargs):
    if not parent:
        return await bot.send_message(chat_id, text, **kwargs)
    params = ReplyParameters(
        message_id=parent, allow_sending_without_reply=False, quote_parse_mode=None,
        quote=quote["quote"] if quote else None,
        quote_position=quote["quote_position"] if quote else None,
        quote_entities=quote.get("quote_entities") if quote else None,
    )
    try:
        return await bot.send_message(chat_id, text, reply_parameters=params, **kwargs)
    except TelegramBadRequest as exc:
        # Повторяем без фрагмента лишь при явном отказе. Удалённый источник
        # не даёт права отправить сообщение вне ветки.
        error = exc.message.lower().replace("_", " ")
        if not quote or not any(reason in error for reason in (
            "quote text invalid", "quote text is invalid", "quote not found", "quoted text not found",
            "quote text not found", "quote is invalid", "quote text is not found",
        )):
            raise
        # В журнале и предпросмотре должна остаться фактическая форма ответа.
        if on_rejected:
            on_rejected()
        params = ReplyParameters(message_id=parent, allow_sending_without_reply=False)
        return await bot.send_message(chat_id, text, reply_parameters=params, **kwargs)
