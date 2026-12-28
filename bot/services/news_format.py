"""Три оформления одной дневниковой записи. Источник и адрес принадлежат программе."""
from __future__ import annotations

from razdel import sentenize

from .. import formatting
from . import war_news

LABELS = {"quote": "С цитатой", "link": "Со ссылкой", "plain": "Только Лиза"}


def _url(material):
    value = material.get("url")
    if value:
        try:
            return str(war_news.address(value))
        except (ValueError, war_news.Unreadable):
            pass
    return ""


def prepare(war, text, *, lead, anchor):
    """При правке сохраняем слова Лизы отдельно от пояснения и пересчитываем границы ссылки."""
    war["line"] = text
    war["lead"] = lead
    anchor = (anchor or "").strip()
    war["anchor"] = anchor if anchor and anchor in text else next(sentenize(text)).text
    if war.get("view") not in available(war):
        war["view"] = "plain"


def available(war):
    result = {}
    if war.get("lead") and len(war["lead"]) + 2 + len(war["line"]) <= 300:
        result["quote"] = LABELS["quote"]
    if _url(war["material"]):
        result["link"] = LABELS["link"]
    result["plain"] = LABELS["plain"]
    return result


def alternatives(war):
    return [(label, key) for key, label in available(war).items() if key != war["view"]]


def render(war):
    line = war["line"]
    view = war["view"]
    if view == "quote":
        quote = war["lead"]
        return quote + "\n\n" + line, [dict(type="blockquote", offset=0, length=formatting.units(quote))]
    if view == "link":
        fragment = war["anchor"]
        start = line.index(fragment)
        return line, [dict(type="text_link", offset=formatting.units(line[:start]),
                           length=formatting.units(fragment), url=_url(war["material"]))]
    return line, []
