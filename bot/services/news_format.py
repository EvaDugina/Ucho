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


def prepare(war, result):
    """Сохраняем части независимо, чтобы смена вида не меняла ни слова."""
    war.update(heading=result["heading"], line=result["text"], lead=result["lead"],
               anchor=result["anchor"])
    war.pop("anchor_start", None)
    if war.get("view") not in available(war):
        war["view"] = "plain"


def manual(war, line, entities):
    """Telegram задаёт диапазон в UTF-16. Запоминаем именно выбранное вхождение."""
    links = [e for e in entities or () if e.type == "text_link"]
    updated = dict(war, line=line, anchor="")
    updated.pop("anchor_start", None)
    if links:
        url = _url(war["material"])
        if len(links) != 1 or not url or _url({"url": links[0].url}) != url:
            raise ValueError("Выдели одну фразу и прикрепи к ней ссылку на исходную статью.")
        link = links[0]
        if link.offset < 0 or link.length <= 0 or link.offset + link.length > formatting.units(line):
            raise ValueError("Выдели фразу целиком.")
        start = len(line.encode("utf-16-le")[:2 * link.offset].decode("utf-16-le"))
        fragment = link.extract_from(line)
        if not fragment.strip():
            raise ValueError("Выдели слово или фразу для ссылки.")
        updated.update(anchor=fragment, anchor_start=start)
    return updated


def prefix_size(war):
    prefix = war.get("lead" if war.get("view") == "quote" else "heading")
    return len(prefix) + 1 if prefix else 0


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
    elif len(war["heading"]) + 1 + len(line) > 300:
        return result
    elif _url(war["material"]) and _position(war) is not None:
        result["link"] = LABELS["link"]
    result["plain"] = LABELS["plain"]
    return result


def needs_anchor(war):
    return ("heading" in war and not war.get("anchor") and "plain" in available(war)
            and bool(_url(war["material"])))


def alternatives(war):
    choices = available(war)
    if needs_anchor(war):
        choices["link"] = LABELS["link"]
    return [(label, key) for key, label in choices.items() if key != war.get("view", "plain")]


def render(war):
    choices = available(war)
    if not choices:
        raise ValueError("Запись длиннее 300 знаков")
    view = war["view"] if war.get("view") in choices else ("plain" if "plain" in choices else "quote")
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
    heading = war["heading"]
    marks = [dict(type="italic", offset=0, length=formatting.units(heading))]
    prefix = heading + "\n"
    if view == "link":
        marks.append(_link(war, prefix + line[:_position(war)]))
    return prefix + line, marks


def _link(war, before):
    return dict(type="text_link", offset=formatting.units(before),
                length=formatting.units(war["anchor"]), url=_url(war["material"]))
