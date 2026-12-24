"""Календарь и свет в Венеции рассчитываются независимо от сводки."""
from datetime import UTC, datetime

import pytest

from bot.services import garden_time, waiting_messages


@pytest.mark.parametrize("hour,minute,expected", [
    (4, 59, "ночь"), (5, 0, "утро"), (10, 59, "утро"), (11, 0, "день"),
    (16, 59, "день"), (17, 0, "вечер"), (22, 59, "вечер"), (23, 0, "ночь"),
])
def test_venice_boundaries(hour, minute, expected):
    instant = datetime(2026, 12, 31, hour, minute, tzinfo=UTC)
    assert garden_time.snapshot(instant)["day_part"] == expected


def test_venice_clock_and_light(weather_http):
    winter = datetime(2026, 12, 31, 23, 47, tzinfo=UTC)
    assert garden_time.snapshot(winter) == {
        "day_part": "ночь",
        "time": {"season": "зима", "month": "январь", "day": 1, "hour": 0, "minute": 47, "light": "темно"},
    }
    summer = garden_time.snapshot(datetime(2026, 6, 21, 18, 15, tzinfo=UTC))
    assert summer["time"] == {
        "season": "лето", "month": "июнь", "day": 21, "hour": 20, "minute": 15, "light": "светло",
    }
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
