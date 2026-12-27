"""Единая точка расчётов. Переключатели текстовых блоков не меняют географию."""
from dataclasses import dataclass


@dataclass(frozen=True)
class City:
    name: str
    latitude: float
    longitude: float
    timezone: str


CITY = City("Париж", 48.86, 2.34, "Europe/Paris")
