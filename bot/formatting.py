"""Оформление относится к конкретному варианту текста. В память попадают только слова."""
from __future__ import annotations

import re
from typing import Literal

from aiogram.types import MessageEntity
from pydantic import BaseModel, ConfigDict, Field

ACCENTS = {"bold", "italic", "underline"}
CREATIVE = {"free", "weather", "question"}
MAX_SPANS = 12


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["bold", "italic", "underline", "strikethrough", "spoiler"]
    text: str = Field(min_length=1, pattern=r"\S")
    occurrence: int = Field(default=1, ge=1)


def instruction(mode):
    if mode in ("poem", "war"):
        return ""
    choices = ("Выбери одну форму для всего ответа: акценты (bold, italic, underline), "
               "зачёркнутая правка (strikethrough) или тайна (spoiler). "
               if mode in CREATIVE else "Разрешён только spoiler на части реплики. ")
    question = ("Сам вопрос всегда виден. Скрывать можно только часть вступления, "
                "отделённого от вопроса точкой, восклицательным знаком или переносом строки. "
                if mode == "question" else "")
    return ("Оформи слова на свой вкус. Обычный текст уместен всегда. " + choices + question +
            "В text оставь чистый текст без разметки. Для выделения можешь добавить к text и mood "
            'поле JSON spans, например [{"type":"spoiler","text":"одну тайну","occurrence":1}]. '
            "Укажи точный фрагмент text и номер его вхождения с единицы. Не пересекай фрагменты. "
            "Не скрывай всю реплику. Без выделений пропусти spans.")


def units(text):
    return len(text.encode("utf-16-le")) // 2


def _check(text, entries, mode):
    if not isinstance(entries, list) or len(entries) > MAX_SPANS:
        raise ValueError("Некорректный список выделений")
    if not entries:
        return
    if mode in ("poem", "war"):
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
    elif mode not in CREATIVE or not (kinds <= ACCENTS or kinds == {"strikethrough"}):
        raise ValueError("Такое сочетание форм недоступно")


def resolve(text, spans, mode):
    ranges = []
    for value in spans:
        span = value if isinstance(value, Span) else Span.model_validate(value)
        start = 0
        for _ in range(span.occurrence):
            pos = text.find(span.text, start)
            if pos < 0:
                raise ValueError("Фрагмент отсутствует в ответе")
            start = pos + len(span.text)
        ranges.append(dict(type=span.type, offset=units(text[:pos]), length=units(span.text)))
    ranges.sort(key=lambda e: e["offset"])
    _check(text, ranges, mode)
    return ranges


def for_result(result, mode):
    return resolve(result["text"], result.get("spans", []), mode)


def slice_ranges(entries, start, size):
    result = []
    for e in entries:
        left = max(start, e["offset"])
        right = min(start + size, e["offset"] + e["length"])
        if left < right:
            result.append(dict(type=e["type"], offset=left - start, length=right - left))
    return result


def per_part(parts, entries):
    pos = 0
    for part in parts:
        size = units(part)
        yield slice_ranges(entries, pos, size)
        pos += size


def telegram(entries):
    return [MessageEntity(**e) for e in entries] or None


def prefix(metadata, text):
    if "entities" not in metadata:
        return metadata
    return dict(metadata, entities=slice_ranges(metadata["entities"], 0, units(text)))


def validate_delivery(letter):
    meta = letter["metadata"]
    if "entities" not in meta and "part_entities" not in letter:
        return
    if "entities" not in meta:
        raise ValueError("Неизвестная версия выделений")
    entries = meta["entities"]
    parts = letter["parts"]
    _check("".join(parts), entries, meta["mode"])
    expected = list(per_part(parts, entries))
    actual = letter.get("part_entities")
    if actual != expected or any(type(e[k]) is not int for part in actual for e in part for k in ("offset", "length")):
        raise ValueError("Оформление не совпадает с частями письма")
