"""Форма дневниковой записи общая для схемы ответа, предпросмотра и инспектора."""
import re

from razdel import sentenize

MAX_SENTENCES = 3

_LINK = re.compile(r"://|www\.|\bt\.me/|\b[\w-]+\.(?:ru|рф|com|org|net|info|ua|news)\b", re.I)


def contains_link(text: str) -> bool:
    return bool(_LINK.search(text))


# В дневнике «упала на пол. Лежу» и «Я. Опять я» встречаются в значении
# полных фраз. Razdel иногда принимает их за сокращение и инициал.
_MISSED_BREAK = re.compile(r"(?:\b(?:пол|ум|им|гор|ком|Я)\.|[!?]|[а-яё]{5,}\.)\s+(?=[А-ЯЁа-яё])")


def paragraph(text: str) -> str:
    return " ".join(text.split())


def war_paragraph(text: str) -> str:
    """В /news отдельная строка для заключительной реплики в скобках передаёт паузу."""
    body, _, last = text.rstrip().rpartition("\n")
    if body.strip() and re.fullmatch(r"\([^()]+\)", last.strip()):
        return paragraph(body) + "\n" + paragraph(last)
    return paragraph(text)


def sentence_count(text: str) -> int:
    # Пропущенный пробел после точки не должен скрывать четвёртую фразу.
    # Саму пунктуацию автора при этом не редактируем.
    spaced = re.sub(r"(?<=[.!?…])(?=[А-ЯЁA-Z])", " ", text)
    return sum(1 + len(_MISSED_BREAK.findall(part.text)) for part in sentenize(spaced))
