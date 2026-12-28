"""Три оформления одной дневниковой записи. Источник и адрес принадлежат программе."""
from __future__ import annotations

from .. import formatting
from ..lisa_text import paragraph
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
    """Правка дневника не меняет фразу для ссылки в отдельном описании."""
    war["line"] = paragraph(text)
    war["lead"] = lead
    war["anchor"] = (anchor or "").strip()
    if war.get("view") not in available(war):
        war["view"] = "plain"


def available(war):
    result = {}
    lead = war.get("lead")
    if lead and len(lead) + 1 + len(paragraph(war["line"])) <= 300:
        result["quote"] = LABELS["quote"]
        # В старых записях модель выбирала фрагмент в словах Лизы.
        if war.get("anchor") and war["anchor"] in lead and _url(war["material"]):
            result["link"] = LABELS["link"]
    result["plain"] = LABELS["plain"]
    return result


def alternatives(war):
    return [(label, key) for key, label in available(war).items() if key != war["view"]]


def render(war):
    line = paragraph(war["line"])
    view = war["view"] if war["view"] in available(war) else "plain"
    if view == "quote":
        quote = war["lead"]
        return quote + "\n" + line, [dict(type="blockquote", offset=0, length=formatting.units(quote))]
    if view == "link":
        lead = war["lead"]
        fragment = war["anchor"]
        start = lead.index(fragment)
        link = dict(type="text_link", offset=formatting.units(lead[:start]),
                    length=formatting.units(fragment), url=_url(war["material"]))
        return lead + " " + line, [link]
    return line, []
