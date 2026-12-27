"""Получение публикаций для /news. Сеть и разбор доступны только программе."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import aiohttp
from yarl import URL

MSK = ZoneInfo("Europe/Moscow")
FEEDS = {
    "АСИ": "https://asi.org.ru/",
    "АиФ": "https://aif.ru/rss/news.php",
    "Коммерсантъ": "https://www.kommersant.ru/RSS/news.xml",
    "Парламентская газета": "https://www.pnp.ru/rss/",
    "ДАН": "https://dan-news.ru/rss.xml",
}
TOPIC = re.compile(
    r"\b(?:украин\w*|донбасс\w*|днр\b|лнр\b|донецк\w*|луганск\w*|"
    r"белгород\w*|курск\w*|судж[аиуе]|запорож\w*|херсон\w*|мариупол\w*|харьков\w*|киев\w*|"
    r"пригранич\w*|брянск\w*|крым\w*|одесс\w*|макеевк\w*|горловк\w*)", re.I)
WAR = re.compile(
    r"обстрел|эвакуац|боев[а-я]+ действ|воен|перемири|переговор|\bудар|атак|бпла\b|"
    r"дрон|беспилот|оборон|обмен|пленн|взрыв|бомб|бежен|гуманитар|ракет|"
    r"воссоедин|разруш|восстанов|войн|фронт|мирн|укрыти|пво\b|"
    r"прекращени[ея] огня|санкци|урегулирован|поставк|киевск\w* режим", re.I)
HUMAN = re.compile(
    r"мирн\w* (?:жител|населен|граждан)|гражданск|эвакуац|жител|реб[её]н|дет[еиья]|"
    r"семь[яиею]|семе[йь]|матер|школ|бежен|убежищ|больниц|врач|волонт[её]р|пострада|ранен|"
    r"жиль[яёе]|жил\w* дом|родител|старик|пожил|инвалид|укрыти|пропавш|без вести|пленн", re.I)
EXPLICIT = re.compile(r"\b(?:СВО|ВСУ|[Сс]пецопераци[яиюе]|[Сс]пециальн\w* военн\w* операци\w*)\b")
LINK = re.compile(r"https?://\S+", re.I)
MAX_TEXT = 6500


class Unreadable(Exception):
    """Технические ошибки наружу не передаём."""


class PublicConnector(aiohttp.TCPConnector):
    # Проверяем именно адреса, которые будут переданы сокету, в том числе после редиректов.
    async def _resolve_host(self, *args, **kwargs):
        records = await super()._resolve_host(*args, **kwargs)
        for record in records:
            addr = ipaddress.ip_address(record["host"])
            if isinstance(addr, ipaddress.IPv6Address):
                addr = addr.ipv4_mapped or addr
            if not addr.is_global or addr.is_multicast or addr.is_reserved:
                raise Unreadable
        return records


def address(value):
    url = URL(value)
    if (url.scheme not in ("http", "https") or not url.host or url.user is not None
            or url.port != (443 if url.scheme == "https" else 80) or len(str(url)) > 2048):
        raise Unreadable
    return url.with_fragment(None)


async def download(value):
    """Одна короткая попытка. Не передаём cookies, ключи бота или настройки прокси."""
    try:
        url = address(value)
        async with asyncio.timeout(20), aiohttp.ClientSession(
            connector=PublicConnector(), cookie_jar=aiohttp.DummyCookieJar(),
            headers={"Accept-Encoding": "gzip, identity"}, auto_decompress=False,
        ) as client:
            for _ in range(4):
                async with client.get(url, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        url = address(url.join(URL(response.headers["Location"])))
                        continue
                    encoding = response.headers.get("Content-Encoding", "identity")
                    if response.status != 200 or encoding not in ("identity", "gzip"):
                        raise Unreadable
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > 5_000_000:
                            raise Unreadable
                    if encoding == "gzip":
                        unzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        body = unzip.decompress(body, 5_000_001)
                        if not unzip.eof or len(body) > 5_000_000:
                            raise Unreadable
                    return body.decode(response.charset or "utf-8-sig"), str(url)
    except (aiohttp.ClientError, OSError, ValueError, LookupError, zlib.error) as exc:
        raise Unreadable from exc
    raise Unreadable


def clean(value):
    return " ".join((value or "").split())


class Article(HTMLParser):
    """Внешний сайт передаёт только данные. Навигация, стили и скрипты в текст не входят."""

    def __init__(self, html):
        super().__init__()
        self.title = self.date = self.description = ""
        self.hidden = self.inside = 0
        self.body = []
        self.paragraphs = []
        self.tag = ""
        self.chars = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "aside", "nav", "footer", "noscript", "form", "svg"):
            self.hidden += 1
        if self.hidden:
            return
        if tag == "article":
            self.inside += 1
        if tag in ("h1", "p", "title"):
            self.tag, self.chars = tag, []
        if tag == "meta":
            fields = dict(attrs)
            name = fields.get("property") or fields.get("name")
            value = clean(fields.get("content"))
            if name == "article:published_time":
                self.date = value
            elif name == "og:title":
                self.title = value
            elif name == "og:description":
                self.description = value

    def handle_data(self, data):
        if self.tag and not self.hidden:
            self.chars.append(data)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "aside", "nav", "footer", "noscript", "form", "svg"):
            self.hidden = max(0, self.hidden - 1)
        if self.hidden:
            return
        if tag == "article":
            self.inside = max(0, self.inside - 1)
        if tag == self.tag:
            text = clean("".join(self.chars))
            if tag == "h1" or (tag == "title" and not self.title):
                self.title = text
            if tag == "p" and text:
                (self.body if self.inside else self.paragraphs).append(text)
            self.tag = ""

    def extract(self):
        parts = self.body or self.paragraphs
        if not self.body and not self.title:
            return ""
        text = "\n".join(dict.fromkeys(parts))
        return text if text else self.description


def timestamp(value):
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    return date if date.tzinfo else None


def asi_items(html):
    # У АСИ дата входит в путь статьи, минуты — в карточку той же ссылки.
    for card in re.findall(r'<article\b[^>]*news-compact[^>]*>(.*?)</article>', html, re.S):
        url = re.search(r'href="(https://asi.org.ru/(?:news|report)/(\d{4}/\d{2}/\d{2})/[^"]+)"', card)
        title = re.search(r'news-compact__title[^>]*>(.*?)</div>', card, re.S)
        clock = re.search(r'>\s*(\d\d?:\d\d)\s*<', card)
        if url and title and clock:
            try:
                date = datetime.strptime(url[2] + " " + clock[1], "%Y/%m/%d %H:%M").replace(tzinfo=MSK)
            except ValueError:
                continue
            yield url[1], date, clean(title[1]), ""


def rss_items(xml):
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
        raise Unreadable
    for item in ET.fromstring(xml).iter("item"):
        title = clean(item.findtext("title"))
        summary = clean(item.findtext("description"))
        summary = clean(unescape(re.sub(r"<[^>]+>", " ", summary)))
        yield clean(item.findtext("link")), timestamp(item.findtext("pubDate")), title, summary


def relevant(text):
    return bool(EXPLICIT.search(text) or (TOPIC.search(text) and WAR.search(text)))


def human(item):
    return bool(HUMAN.search(item["title"] + " " + item["text"]))


async def feed(name, url, now):
    try:
        raw, _ = await download(url)
        rows = list(asi_items(raw) if name == "АСИ" else rss_items(raw))
        if not rows or not any(date for _, date, _, _ in rows):
            return None
        result = []
        for link, date, title, text in rows:
            if not date or not now - timedelta(hours=24) <= date <= now or not title or not link:
                continue
            if not relevant(title + " " + text):
                continue
            if URL(link).host != URL(url).host or len(link) > 2048:
                continue
            result.append(dict(source=name, title=title[:350], url=link, date=date.isoformat(),
                               text=text if len(text) <= MAX_TEXT else ""))
        return result
    except (Unreadable, ET.ParseError, ValueError):
        return None


async def collect():
    now = datetime.now(timezone.utc)
    feeds = await asyncio.gather(*(feed(name, url, now) for name, url in FEEDS.items()))
    names = [name for name, rows in zip(FEEDS, feeds) if rows is not None]
    unique = {}
    for rows in feeds:
        for item in rows or []:
            unique.setdefault(item["title"].casefold(), item)
    items = sorted(unique.values(), key=lambda x: (human(x), timestamp(x["date"])), reverse=True)
    return names, items


def substantive(text, title=""):
    # Заголовок или его повтор не заменяет содержательный анонс.
    rest = clean(text).casefold().removeprefix(clean(title).casefold()).strip(" .…–—-")
    return (len(rest) >= 45 and len(re.findall(r"\w+", rest)) >= 7
            and not text.rstrip().endswith(("...", "…", "[…]")))


async def read(item):
    if substantive(item["text"], item["title"]) and not item.get("link_only"):
        return item
    if not item.get("url"):
        raise Unreadable
    try:
        html, final = await download(item["url"])
        page = Article(html)
        title = item["title"] or page.title[:350]
        text = page.extract()
        if not substantive(text, title) or len(text) > MAX_TEXT:
            # Для больших статей допустим только отдельный полноценный лид.
            text = page.description
        if not page.title or re.search(
            r"captcha|access denied|страница не найдена|ошибка 40[134]|проверка браузера|вы не робот",
            page.title, re.I,
        ):
            raise Unreadable
        if not item.get("link_only") and URL(final).host != URL(item["url"]).host:
            raise Unreadable
        if not substantive(text, title) or len(text) > MAX_TEXT:
            raise Unreadable
        date = timestamp(page.date)
        return dict(source=item["source"] or URL(final).host, url=final, title=title, text=text,
                    date=item["date"] or (date.isoformat() if date else ""))
    except (ValueError, AssertionError) as exc:
        raise Unreadable from exc


async def candidates(rows):
    """До выбора события читаем и статьи без анонсов. После выбора замены нет."""
    async def candidate(row):
        try:
            return await read(row)
        except Unreadable:
            return None

    # Одновременно открываем не больше трёх статей. Сохраняем порядок подборки.
    materials = []
    missing = []
    for row in rows:
        if substantive(row["text"], row["title"]):
            materials.append(row)
        elif len(missing) < 3:
            missing.append(row)
        if len(materials) >= 20:
            break
    if missing:
        materials.extend(x for x in await asyncio.gather(*map(candidate, missing)) if x)
    if not materials:
        # Иногда целая лента состоит из заголовков.
        for start in range(3, len(rows), 3):
            batch = await asyncio.gather(*map(candidate, rows[start:start + 3]))
            materials.extend(x for x in batch if x)
            if materials:
                break
    materials.sort(key=lambda x: (human(x), timestamp(x["date"])), reverse=True)
    return materials[:20]


async def manual(text, source="Материал собеседника", published=""):
    text = text.strip()
    if LINK.fullmatch(text):
        return await read(dict(source="", url=text, title="", date="", text="", link_only=True))
    if len(text) > MAX_TEXT or len(re.findall(r"\w+", LINK.sub("", text))) < 3:
        raise Unreadable
    return dict(source=source, title="", date=published, url="", text=text)


def label(item):
    if not item or not item.get("source"):
        return ""
    date = timestamp(item.get("date"))
    stamp = date.astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК") if date else "дата публикации неизвестна"
    return "\n".join(filter(None, (f"Источник · {item['source']} · {stamp}", item["title"], item["url"])))
