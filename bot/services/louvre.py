"""Город Сада задаётся при разработке вместе с prompts/apples/place.md."""
from dataclasses import dataclass


@dataclass(frozen=True)
class City:
    name: str
    latitude: float
    longitude: float
    timezone: str


CITY = City("Венеция", 45.44, 12.33, "Europe/Rome")
