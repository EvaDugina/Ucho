"""Местный день Сада. Координаты нужны только для поиска по встроенной карте."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from tzfpy import get_tz

if TYPE_CHECKING:
    from .louvre import Point

PARTS = ("ночь", "утро", "день", "вечер")


def at_point(point: Point, instant: datetime | None = None) -> str:
    # Часовой пояс учитывает переходы на летнее время. Свет за окном может
    # расходиться с местными часами, особенно во время белых ночей.
    zone = ZoneInfo(get_tz(point.longitude, point.latitude))
    local = (instant or datetime.now(UTC)).astimezone(zone)
    return PARTS[local.hour // 6]


def current() -> str:
    from . import louvre

    try:
        return at_point(louvre.garden())
    except (OSError, ValueError, KeyError):
        # Повреждённая точка не должна помешать записи исходного сообщения.
        return at_point(louvre.PETERSBURG)


def from_weather(weather: dict | None) -> str | None:
    """В старых погодных записях часть суток ещё не сохранялась отдельно."""
    if weather and isinstance(weather.get("local_time"), str):
        try:
            return PARTS[datetime.fromisoformat(weather["local_time"]).hour // 6]
        except ValueError:
            pass
    return None
