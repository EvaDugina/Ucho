"""Лиза знает местную часть суток без доступа к прогнозу и точным часам."""
from datetime import UTC, datetime

import pytest

from bot.services import garden_time, louvre, waiting_messages


@pytest.mark.parametrize("hour,minute,expected", [
    (2, 59, "ночь"), (3, 0, "утро"), (8, 59, "утро"), (9, 0, "день"),
    (14, 59, "день"), (15, 0, "вечер"), (20, 59, "вечер"), (21, 0, "ночь"),
])
def test_petersburg_boundaries(hour, minute, expected):
    instant = datetime(2026, 12, 31, hour, minute, tzinfo=UTC)
    assert garden_time.at_point(louvre.PETERSBURG, instant) == expected


def test_garden_zone_follows_location_and_summer_time(as_user, weather_http):
    assert louvre.garden() == louvre.PETERSBURG
    new_york = louvre.Point(latitude=40.74, longitude=-74)
    winter = datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
    assert garden_time.at_point(louvre.garden(), winter) == "день"
    assert garden_time.at_point(new_york, winter) == "ночь"
    assert garden_time.at_point(new_york, winter.replace(month=7)) == "утро"
    weather_http.get.assert_not_called()


def test_legacy_snapshot_keeps_its_local_part():
    assert garden_time.from_weather({"local_time": "2026-05-03T18:07"}) == "вечер"
    assert garden_time.from_weather({"local_time": "?"}) is None
    assert garden_time.from_weather({}) is None


def test_findings_share_one_deck_regardless_of_garden_time(as_user, monkeypatch):
    monkeypatch.setattr(garden_time, "current", lambda: pytest.fail("Находки не зависят от времени Сада"))
    monkeypatch.setattr(waiting_messages.random, "random", lambda: 0.9)
    monkeypatch.setitem(waiting_messages._decks, (1, as_user, "common"), ([1, 0], None))
    assert waiting_messages.next_finding(1, as_user, "free") == waiting_messages.catalog()["common"][0]
    assert waiting_messages.next_finding(1, as_user, "weather") == waiting_messages.catalog()["common"][1]
