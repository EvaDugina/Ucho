"""Выпуск по Москве, повторные запуски и общие для /news и /send отметки."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_admin_expansion import rig as admin_rig
from test_owner import click, mount, private
from test_war import ANSWER, TEXT, article
from test_war import model as news_model

from bot import config, lisa_mode, session_log, userctx
from bot.errors import LLMError
from bot.services import news_day as day
from bot.services import war_news as news
from bot.services import war_voice as voice

rig = admin_rig
model = news_model
pytestmark = pytest.mark.asyncio
TODAY = datetime(2026, 12, 28, 6, tzinfo=news.MSK)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path)
    monkeypatch.setattr(config, "LLM_COOLDOWN_SEC", 0)


def seed(bot, rows):
    doc = day.load(bot, day.issue_date())
    doc.update(articles={r["id"]: r for r in rows}, names=["Редакция"], ready=True,
               frozen=True, selected=[r["id"] for r in rows], used=[], sending={})
    day.save(doc)
    return doc


async def test_calendar_and_cost_of_one_day_without_owner(monkeypatch):
    assert day.issue_date(TODAY - timedelta(seconds=1)) == date(2026, 12, 26)
    assert day.issue_date(TODAY) == date(2026, 12, 27)
    assert day.issue_date(datetime.fromisoformat("2026-12-28T21:00:00+00:00")) == date(2026, 12, 27)
    feeds = {"ДАН": "https://example.org/feed", "АиФ": "https://example.org/down"}
    calls = Counter()
    start = TODAY - timedelta(days=1, hours=6)

    async def fetch(url):
        calls[url] += 1
        if url == feeds["АиФ"]:
            raise news.Unreadable
        if url == feeds["ДАН"]:
            # Короткая лента. В каждом интервале на виду только последний материал.
            stamp = min(now, TODAY.replace(hour=0))
            return (f"<rss><item><title>В Киеве после обстрела {stamp}</title>"
                    f"<link>https://example.org/post/{stamp.timestamp()}</link>"
                    f"<description>{TEXT}</description><pubDate>{stamp.isoformat()}</pubDate></item></rss>"), url
        return f'<title>Репортаж</title><article><p>{TEXT} Полный текст {url}</p></article>', url

    monkeypatch.setattr(news, "FEEDS", feeds)
    monkeypatch.setattr(news, "download", fetch)
    morning = AsyncMock(side_effect=lambda rows, earlier: rows[:1])
    monkeypatch.setattr(voice, "morning", morning)
    for hour in (0, 4, 6, 8, 12, 16, 20, 24, 28, 30):
        now = start + timedelta(hours=hour)
        await asyncio.gather(day.update(77, now), day.update(77, now))
    doc = day.load(77, day.issue_date(TODAY))
    assert doc["ready"] and doc["names"] == ["ДАН"] and len(doc["articles"]) == 7
    assert all("Полный текст" in r["text"] for r in doc["articles"].values())
    assert len(day.load(77, TODAY.date())["articles"]) == 1
    assert not day.load(78, day.issue_date(TODAY))["articles"]
    assert not day.path_for(77, date(2026, 12, 26)).exists()
    assert calls[feeds["ДАН"]] == calls[feeds["АиФ"]] == 10
    assert sum(calls.values()) == 28
    morning.assert_awaited_once()


async def test_resume_after_first_twenty_and_deduplicate(monkeypatch):
    rows = [article(title=str(i), text=f"{i} {TEXT}", url=f"https://example.org/{i}") for i in range(24)]
    rows.append(article(title="Та же статья", text=rows[0]["text"], full=False))
    doc = day.load(2, day.issue_date())
    doc.update(names=["Редакция"], articles={r["id"]: r for r in rows})
    pick = AsyncMock(side_effect=[[rows[1]], LLMError("сбой"), [rows[22]]])
    monkeypatch.setattr(voice, "morning", pick)
    with pytest.raises(LLMError):
        await day.prepare(doc)
    with pytest.raises(day.Notice, match="Сбой"):
        await day.edition(2, automatic=True)
    _, all_rows = await day.edition(2)
    assert len(all_rows) == 24
    for _ in range(2):
        await day.prepare(day.load(2, day.issue_date()))
    assert [len(c.args[0]) for c in pick.await_args_list] == [20, 4, 4]
    assert pick.await_args.args[1] == [rows[1]]
    assert {r["title"] for r in (await day.edition(2, automatic=True))[1]} == {"1", "22"}


async def test_failures_and_empty_selection_are_distinct(monkeypatch):
    with pytest.raises(day.Notice, match="ещё не прочитаны"):
        await day.edition(3, automatic=True)
    collect = AsyncMock(side_effect=[([], []), (["АСИ"], [])])
    monkeypatch.setattr(news, "collect", collect)
    with pytest.raises(day.Notice, match="прочитать ленты"):
        await day.update(3)
    with pytest.raises(day.Notice, match="прочитать ленты"):
        await day.edition(3)
    await day.update(3)
    with pytest.raises(voice.NoDetail):
        await day.edition(3, automatic=True)
    assert await day.edition(3) == (["АСИ"], [])


async def test_read_local_fallback_and_kommersant(monkeypatch):
    row = article()
    row.pop("issue")
    get = AsyncMock(side_effect=news.Unreadable)
    monkeypatch.setattr(news, "download", get)
    assert not (await news.story(row))["full"]
    assert await news.story(dict(row, text=row["title"])) is None
    with pytest.raises(news.Unreadable):
        await news.read(article(text="нет"))
    assert get.await_count == 2
    html = f'<title>Статья</title><p>Меню</p><div class="doc-text-block__paragraph">{TEXT}</div>'
    assert news.Article(html).extract() == TEXT
    text = news.excerpt("Начало.\n" + ("Шум." * 450 + "\n") * 5 + "«Это мой дом», — сказала она.")
    assert len(text) <= news.MAX_TEXT and "мой дом" in text


async def test_reserve_rechecks_after_model_and_recovers(monkeypatch):
    row = article()
    seed(6, [row])

    async def delayed(items):
        await asyncio.sleep(0)
        return items[0], "plain"

    monkeypatch.setattr(voice, "occasion", delayed)
    results = await asyncio.gather(*(day.reserve(6, [row], None) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(x, day.Notice) for x in results) == 1
    day.release(6, row)
    monkeypatch.setattr(session_log, "iter_events", lambda **kw: [])
    day.delivery(6, row, "sending", "war-6-first")
    with pytest.raises(day.Unconfirmed):
        day.available(6, [row], None)
    day.resolve(6, row, "war-6-first", False)
    assert day.available(6, [row], None) == [row]
    day.delivery(6, row, "sending", "war-6-next")
    with pytest.raises(day.Notice, match="уже изменился"):
        day.resolve(6, row, "war-6-first", True)
    monkeypatch.setattr(session_log, "iter_events", lambda **kw: [
        dict(session_id="war-6-next", role="assistant", kind="war")])
    with pytest.raises(day.Notice, match="уже использованы"):
        day.available(6, [row], None)


@pytest.mark.parametrize("wartime", [False, True])
async def test_both_modes_only_available_masks(wartime, model):
    with lisa_mode.using(wartime):
        row = article()
        chosen, mask = await voice.occasion([row])
        assert chosen == row and mask == "plain"
        assert await voice.personal({"material": row, "first_mask": mask})
    assert [c.args[0] for c in model.await_args_list] == ["war_occasion", "lisa_war"]


async def test_send_reserves_then_uses_on_saved_draft(rig, model):
    await rig.active()
    row = article()
    bot = rig.bot.id
    seed(bot, [row])
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    await click(rig, "Лиза выберет")
    assert not day.load(bot, day.issue_date())["used"]
    await click(rig, "Продолжить")
    assert (await click(rig, "Без адресата")).text == ANSWER
    assert day.load(bot, day.issue_date())["used"] == [row["id"]]
    assert [c.args[0] for c in model.await_args_list] == ["war_occasion", "lisa_war"]
    await private(rig, "/news")
    assert "уже использованы" in (await click(rig, "Лиза выберет")).text


async def test_uncertain_personal_delivery_waits_for_owner(rig, model):
    row = article()
    bot = rig.bot.id
    seed(bot, [row])
    day.delivery(bot, row, "sending", f"war-{bot}-abc")
    await private(rig, "/news")
    assert "получить запись" in (await click(rig, "Лиза выберет")).text
    model.assert_not_awaited()
    await click(rig, "Не дошла")
    assert (await click(rig, "Лиза выберет")).text == ANSWER
    assert not day.load(bot, day.issue_date())["sending"]


async def test_cancel_automatic_send_frees_first_story(rig, model):
    await rig.active()
    row = article()
    seed(rig.bot.id, [row])
    await private(rig, "/send")
    await click(rig, "Группа")
    await click(rig, "Новости")
    menu = await click(rig, "Лиза выберет")
    with pytest.raises(day.Notice, match="выбраны"):
        day.available(rig.bot.id, [row], rig.service.publisher.book)
    await click(rig, "Отмена", menu)
    await private(rig, "/news")
    assert (await click(rig, "Лиза выберет")).text == ANSWER


async def test_expired_pages_do_not_retire_variant_or_keep_articles(rig, model, monkeypatch):
    row = article()
    seed(rig.bot.id, [row])
    await private(rig, "/news")
    page = await click(rig, "Выбрать новость")
    reply = await click(rig, "1 ·", page)
    assert TEXT not in rig.service.publisher.war.pages.path.read_text("utf-8")
    mount(rig)
    tomorrow = day.issue_date() + timedelta(days=1)
    monkeypatch.setattr(day, "issue_date", lambda: tomorrow)
    await click(rig, "1 ·", page)
    assert model.await_count == 2
    assert (await click(rig, "Ещё вариант", reply)).text == ANSWER
    assert model.await_count == 3


async def test_five_feeds_and_paused_stories_before_deduplication(monkeypatch):
    feed = AsyncMock(return_value=[])
    monkeypatch.setattr(news, "feed", feed)
    names, _ = await news.collect(now=TODAY)
    assert set(names) == {"АСИ", "АиФ", "Коммерсантъ", "Парламентская газета", "ДАН"}
    assert feed.await_count == 5
    active = article(source="Коммерсантъ")
    paused = [article(source=name, url=url, text=TEXT + " Ещё один абзац.")
              for name, url in news.REGIONAL.items()]
    doc = day.load(7, day.issue_date())
    doc.update(names=[*names, *news.REGIONAL], articles={r["id"]: r for r in [*paused, active]})
    morning = AsyncMock(return_value=[active])
    monkeypatch.setattr(voice, "morning", morning)
    await day.prepare(doc)
    morning.assert_awaited_once_with([active], [])
    assert await day.edition(7, automatic=True) == (names, [active])


async def test_paused_source_in_resumed_and_ready_issues(monkeypatch):
    old = article(source="SumyPost", url="https://example.org/old")
    first = article(source="ДАН", url="https://example.org/first")
    last = article(source="АиФ", url="https://example.org/last")
    doc = seed(8, [old, first, last])
    doc.update(names=["SumyPost", "ДАН", "АиФ"], sending={old["id"]: "pending"})
    day.save(doc)
    for automatic in (False, True):
        names, rows = await day.edition(8, automatic=automatic)
        assert names == ["ДАН", "АиФ"] and len(rows) == 2 and old not in rows
    assert day.load(8, day.issue_date()) == doc

    doc.update(ready=False, cursor=2, selected=[old["id"], first["id"]], sending={})
    morning = AsyncMock(return_value=[last])
    monkeypatch.setattr(voice, "morning", morning)
    await day.prepare(doc)
    morning.assert_awaited_once_with([last], [first])
    assert doc["cursor"] == 2 and doc["selected"] == [first["id"], last["id"]]


async def test_old_button_cannot_send_paused_article_to_model(rig, model, monkeypatch):
    row = article(source="SumyPost")
    doc = seed(rig.bot.id, [row])
    doc["names"] = [row["source"]]
    day.save(doc)
    with monkeypatch.context() as before:
        before.setattr(news, "PAUSED", set())
        await private(rig, "/news")
        menu = await click(rig, "Выбрать новость")
    mount(rig)
    assert "источник временно отключён" in (await click(rig, "1 ·", menu)).text
    model.assert_not_awaited()


async def test_regional_short_feed_pages_stop_at_previous_poll(monkeypatch):
    url = news.REGIONAL["SumyPost"]

    async def download(link):
        page = 1 if link == url else int(link.rsplit("=", 1)[1])
        stamp = TODAY - timedelta(hours=page)
        return (f"<rss><item><title>Після обстрілу Сум</title><pubDate>{stamp.isoformat()}</pubDate>"
                f"<link>https://sumypost.com/{page}</link></item></rss>"), link

    get = AsyncMock(side_effect=download)
    monkeypatch.setattr(news, "download", get)
    rows = await news.feed("SumyPost", url, TODAY, since=TODAY - timedelta(days=1),
                           previous=(TODAY - timedelta(hours=3)).isoformat())
    assert len(rows) == get.await_count == 3
    assert get.await_args.args == (url + "?paged=3",)


async def test_start_crossing_six_catches_up(monkeypatch):
    morning = day.issue_date(TODAY)
    previous = morning - timedelta(days=1)
    dates = iter((previous, morning, morning, morning))
    monkeypatch.setattr(day, "issue_date", lambda: next(dates))
    update = AsyncMock()
    monkeypatch.setattr(day, "update", update)
    await day.run(11)
    assert update.await_count == 2


async def test_broken_articles_do_not_look_like_editorial_refusal(monkeypatch):
    stamp = datetime.combine(day.issue_date(), TODAY.timetz())
    row = article(date=stamp.isoformat())
    monkeypatch.setattr(news, "collect", AsyncMock(return_value=(["Редакция"], [row])))
    monkeypatch.setattr(news, "story", AsyncMock(return_value=None))
    await day.update(55)
    for automatic in (True, False):
        with pytest.raises(day.Notice, match="прочитать статьи"):
            await day.edition(55, automatic=automatic)
