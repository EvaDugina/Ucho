"""Три оформления одной дневниковой записи. Для записей Лизы адрес берём из материала."""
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


def prepare(war, result):
    """Сохраняем части независимо, чтобы смена вида не меняла ни слова."""
    war.pop("dateline", None)
    war.update(heading=result["heading"], line=result["text"],
               lead=result["lead"], anchor=result["anchor"])
    war.pop("anchor_start", None)
    if war.get("view") not in available(war):
        war["view"] = "plain"


def _prefix(war, view):
    if view == "quote":
        return war["lead"]
    return war.get("heading", "")


def prefix_size(war, view=None):
    prefix = _prefix(war, view or war.get("view", "plain"))
    return len(prefix) + 1 if prefix else 0


def _link_fits(war):
    return len(war["line"]) + prefix_size(war, "link") <= 300 and bool(_url(war["material"]))


def _position(war):
    line, fragment = war["line"], war.get("anchor")
    if not fragment:
        return None
    start = war.get("anchor_start", line.find(fragment))
    if start >= 0 and line.startswith(fragment, start):
        return start
    return None


def available(war):
    result = {}
    lead = war.get("lead")
    legacy = "heading" not in war
    line = paragraph(war["line"]) if legacy else war["line"]
    if lead and len(lead) + 1 + len(line) <= 300:
        result["quote"] = LABELS["quote"]
    if legacy:
        # Старые кнопки и уже сохранённые черновики читаем в их исходном формате.
        if "quote" in result and war.get("anchor") and war["anchor"] in lead and _url(war["material"]):
            result["link"] = LABELS["link"]
    elif _position(war) is not None and _link_fits(war):
        result["link"] = LABELS["link"]
    if len(line) + prefix_size(war, "plain") <= 300:
        result["plain"] = LABELS["plain"]
    return result


def alternatives(war):
    return [(label, key) for key, label in available(war).items() if key != war.get("view", "plain")]


def render(war):
    choices = available(war)
    if not choices:
        raise ValueError("Запись длиннее 300 знаков")
    view = war.get("view", "plain")
    if view not in choices:
        view = "plain" if "plain" in choices else next(iter(choices))
    legacy = "heading" not in war
    line = paragraph(war["line"]) if legacy else war["line"]
    if view == "quote":
        quote = war["lead"]
        return quote + "\n" + line, [dict(type="blockquote", offset=0, length=formatting.units(quote))]
    if legacy:
        if view == "plain":
            return line, []
        lead = war["lead"]
        return lead + " " + line, [_link(war, lead[:lead.index(war["anchor"])])]
    heading = _prefix(war, view)
    marks = []
    prefix = ""
    if heading:
        marks.append(dict(type="italic", offset=0, length=formatting.units(heading)))
        prefix = heading + "\n"
    if view == "link":
        marks.append(_link(war, prefix + line[:_position(war)]))
    return prefix + line, marks


def _link(war, before):
    return dict(type="text_link", offset=formatting.units(before),
                length=formatting.units(war["anchor"]), url=_url(war["material"]))
