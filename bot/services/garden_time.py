"""Местное время и свет в Саду не зависят от доступности погодной сводки."""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import elevation

from . import louvre

PARTS = ("ночь", "утро", "день", "вечер")
MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь",
          "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь")


def local_time(instant: datetime | None = None) -> datetime:
    return (instant or datetime.now(UTC)).astimezone(ZoneInfo(louvre.CITY.timezone))


def current() -> str:
    return PARTS[local_time().hour // 6]


def snapshot(instant: datetime | None = None) -> dict:
    city = louvre.CITY
    local = local_time(instant)
    season = (local.month % 12) // 3
    if city.latitude < 0:
        season = (season + 2) % 4
    # До конца гражданских сумерек детали Сада ещё различимы.
    sun = elevation(Observer(city.latitude, city.longitude), local, with_refraction=False)
    return {
        "day_part": PARTS[local.hour // 6],
        "time": {
            "season": ("зима", "весна", "лето", "осень")[season],
            "month": MONTHS[local.month - 1], "day": local.day,
            "hour": local.hour, "minute": local.minute,
            "light": "светло" if sun >= -6 else "темно",
        },
    }


def from_weather(weather: dict | None) -> str | None:
    """В старых погодных записях часть суток ещё не сохранялась отдельно."""
    if weather and isinstance(weather.get("local_time"), str):
        try:
            return PARTS[datetime.fromisoformat(weather["local_time"]).hour // 6]
        except ValueError:
            pass
    return None
