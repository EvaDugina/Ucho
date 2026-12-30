"""Оформление относится к конкретному варианту текста. В память попадают только слова."""
from __future__ import annotations

import re
from typing import Literal

from aiogram.types import LinkPreviewOptions, MessageEntity
from pydantic import BaseModel, ConfigDict, Field

ACCENTS = {"bold", "italic", "underline"}
QUOTE_STYLES = ACCENTS | {"strikethrough", "spoiler", "custom_emoji", "date_time"}
CREATIVE = {"free", "weather", "question"}
MAX_SPANS = 12
THOUGHT_LIMIT = 180
THOUGHT_FORMAT = (
    "Верни JSON с полями text (одна короткая мысль вслух от первого лица без вопросов и обращений) "
    f"и mood (твоё настроение). В text одно предложение, изредка два, в одну строку до {THOUGHT_LIMIT} знаков."
)


class Fragment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, pattern=r"\S")
    occurrence: int = Field(default=1, ge=1)

    def start(self, source):
        start = 0
        for _ in range(self.occurrence):
            pos = source.find(self.text, start)
            if pos < 0:
                return None
            start = pos + len(self.text)
        return pos


class Span(Fragment):
    type: Literal["spoiler"]


def instruction(mode):
    if mode in ("poem", "war"):
        return ""
    if mode not in CREATIVE:
        plain = "Пиши обычным текстом без выделений, разметки и пустых строк. "
        if mode not in {"reaction", "reply"}:
            return plain + "Верни только text и mood."
        source = "message" if mode == "reaction" else "последнего сообщения участника в history"
        return (plain + "Можно ответить обычной репликой или на точную цитату из " + source + ". "
                'Только во втором случае добавь к text и mood поле "quote": '
                '{"text":"точный фрагмент","occurrence":1}. Номер вхождения с единицы. '
                "Не повторяй цитату в ответе. Не цитируй другие сообщения.")
    question = ("Сам вопрос всегда виден. Скрывать можно только часть вступления, "
                "отделённого от вопроса точкой, восклицательным знаком или переносом строки. "
                if mode == "question" else "")
    return ("Обычный текст или спойлер на части реплики. Другие выделения исключены. " + question +
            "В text оставь чистый текст без разметки. Для выделения можешь добавить к text и mood "
            'поле JSON spans, например [{"type":"spoiler","text":"одну тайну","occurrence":1}]. '
            "Укажи точный фрагмент text и номер его вхождения с единицы. Не пересекай фрагменты. "
            "Не скрывай всю реплику. Без выделений пропусти spans.")


def units(text):
    return len(text.encode("utf-16-le")) // 2


def _check(text, entries, mode, *, saved=False):
    if not isinstance(entries, list) or len(entries) > MAX_SPANS:
        raise ValueError("Некорректный список выделений")
    if not entries:
        return
    # В старых доставках остаются диапазоны, которых больше нет в схеме генерации.
    if mode not in CREATIVE and not (saved and mode == "reaction"):
        raise ValueError("Оформление этого режима фиксировано")
    kinds = set()
    end = 0
    visible = []
    raw = text.encode("utf-16-le")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"type", "offset", "length"}:
            raise ValueError("Некорректное выделение")
        kind, pos, length = entry["type"], entry["offset"], entry["length"]
        if (not isinstance(kind, str) or type(pos) is not int or type(length) is not int
                or pos < end or length <= 0 or (pos + length) * 2 > len(raw)):
            raise ValueError("Некорректные границы выделения")
        # Декодирование по обе стороны не допускает разрезания пары UTF-16.
        visible.append(raw[end*2:pos*2].decode("utf-16-le"))
        end = pos + length
        raw[pos*2:end*2].decode("utf-16-le")
        kinds.add(kind)
    rest = raw[end*2:].decode("utf-16-le")
    if kinds == {"spoiler"}:
        if not "".join([*visible, rest]).strip():
            raise ValueError("Должна остаться видимая часть реплики")
        if mode == "question" and not re.search(r"[.!…\n]\s*[^?\s][^?]*\?\s*$", rest):
            raise ValueError("Вопрос должен быть виден целиком")
    elif not saved or mode not in CREATIVE or not (kinds <= ACCENTS or kinds == {"strikethrough"}):
        raise ValueError("Такое сочетание форм недоступно")


def resolve(text, spans, mode):
    ranges = []
    for value in spans:
        span = value if isinstance(value, Span) else Span.model_validate(value)
        pos = span.start(text)
        if pos is None:
            raise ValueError("Фрагмент отсутствует в ответе")
        ranges.append(dict(type=span.type, offset=units(text[:pos]), length=units(span.text)))
    ranges.sort(key=lambda e: e["offset"])
    _check(text, ranges, mode)
    return ranges


def for_result(result, mode):
    return resolve(result["text"], result.get("spans", []), mode)


def manual_entities(text, entities):
    """Сохраняем диапазоны Telegram без пересборки по совпадениям слов."""
    encoded = text.encode("utf-16-le")
    marks = []
    for entity in entities or ():
        left = entity.offset * 2
        right = left + entity.length * 2
        if not 0 <= left < right <= len(encoded):
            raise ValueError("Выделение выходит за границы текста.")
        # Telegram считает пары суррогатов за две позиции. Не разрезаем эмодзи.
        encoded[left:right].decode("utf-16-le")
        marks.append(entity.model_dump(mode="json", exclude_none=True))
    return marks


def slice_ranges(entries, start, size):
    result = []
    for e in entries:
        left = max(start, e["offset"])
        right = min(start + size, e["offset"] + e["length"])
        if left < right:
            # Ссылка, язык блока кода и другие параметры относятся к выделению.
            result.append(dict(e, offset=left - start, length=right - left))
    return result


def per_part(parts, entries):
    pos = 0
    for part in parts:
        size = units(part)
        yield slice_ranges(entries, pos, size)
        pos += size


def telegram(entries):
    return [MessageEntity(**e) for e in entries] or None


def link_options(entries):
    # У встроенной ссылки на новость должна остаться только фраза Лизы.
    if any(e["type"] == "text_link" for e in entries or ()):
        return {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
    return {}


def prefix(metadata, text):
    if "entities" not in metadata:
        return metadata
    return dict(metadata, entities=slice_ranges(metadata["entities"], 0, units(text)))


def _check_quote(value):
    if (not isinstance(value, dict) or value.keys() - {"quote", "quote_position", "quote_entities"}
            or type(value.get("quote_position")) is not int or value["quote_position"] < 0
            or not isinstance(value.get("quote"), str) or not value["quote"].strip() or len(value["quote"]) > 1024
            or not isinstance(value.get("quote_entities", []), list)):
        raise ValueError("Некорректная цитата")
    raw = value["quote"].encode("utf-16-le")
    for mark in value.get("quote_entities", []):
        entity = MessageEntity.model_validate(mark, strict=True)
        end = entity.offset + entity.length
        if (entity.type not in QUOTE_STYLES or entity.offset < 0 or entity.length < 1 or end * 2 > len(raw)):
            raise ValueError("Некорректное выделение цитаты")
        # В цитате допустимы вложенные выделения, но каждая граница должна быть целой.
        raw[entity.offset * 2:end * 2].decode("utf-16-le")


def validate_delivery(letter):
    meta = letter["metadata"]
    if "reply_quote" in meta:
        if (meta["mode"] != "reaction" or "entities" in meta
                or type(letter.get("reply")) is not int or letter["reply"] <= 0):
            raise ValueError("Недопустимый адресат цитаты")
        _check_quote(meta["reply_quote"])
    if "entities" not in meta and "part_entities" not in letter:
        return
    if "entities" not in meta:
        raise ValueError("Неизвестная версия выделений")
    entries = meta["entities"]
    parts = letter["parts"]
    _check("".join(parts), entries, meta["mode"], saved=True)
    expected = list(per_part(parts, entries))
    actual = letter.get("part_entities")
    if actual != expected or any(type(e[k]) is not int for part in actual for e in part for k in ("offset", "length")):
        raise ValueError("Оформление не совпадает с частями письма")
