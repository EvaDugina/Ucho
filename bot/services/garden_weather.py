"""Текущая погода сада. Недоступность прогноза не мешает сочинить миниатюру."""
from __future__ import annotations

import logging
from datetime import datetime

from aiohttp import ClientError, ClientSession, ClientTimeout
from pydantic import BaseModel, ConfigDict, Field

from . import louvre

log = logging.getLogger(__name__)
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
UNITS = {"temperature_2m": "°C", "apparent_temperature": "°C", "precipitation": "mm", "wind_speed_10m": "m/s"}
CONDITIONS = {
    0: "ясно", 1: "преимущественно ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман с изморозью",
    51: "слабая морось", 53: "морось", 55: "сильная морось",
    56: "слабая переохлаждённая морось", 57: "сильная переохлаждённая морось",
    61: "слабый дождь", 63: "дождь", 65: "сильный дождь",
    66: "слабый ледяной дождь", 67: "сильный ледяной дождь",
    71: "слабый снег", 73: "снег", 75: "сильный снег", 77: "снежные зёрна",
    80: "небольшой ливень", 81: "ливень", 82: "сильный ливень",
    85: "слабый ливневый снег", 86: "сильный ливневый снег",
    95: "гроза", 96: "гроза с мелким градом", 97: "сильная гроза", 99: "гроза с крупным градом",
}


class Current(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True)

    time: str
    temperature_2m: float
    apparent_temperature: float
    precipitation: float = Field(ge=0)
    wind_speed_10m: float = Field(ge=0)
    weather_code: int
    is_day: int = Field(ge=0, le=1)

    def for_miniature(self) -> dict:
        # Не передаём произвольные поля и строки провайдера, в том числе координаты.
        return {
            "local_time": datetime.strptime(self.time, "%Y-%m-%dT%H:%M").isoformat(timespec="minutes"),
            "temperature_c": self.temperature_2m,
            "feels_like_c": self.apparent_temperature,
            "precipitation_mm": self.precipitation,
            "wind_m_s": self.wind_speed_10m,
            "condition": CONDITIONS[self.weather_code],
            "is_day": bool(self.is_day),
        }


async def _fetch(point: louvre.Point) -> dict:
    params = {
        "latitude": f"{point.latitude:.2f}", "longitude": f"{point.longitude:.2f}",
        "current": "temperature_2m,apparent_temperature,precipitation,wind_speed_10m,weather_code,is_day",
        "timezone": "auto", "temperature_unit": "celsius", "precipitation_unit": "mm",
        "wind_speed_unit": "ms",
    }
    async with ClientSession(timeout=ClientTimeout(total=3)) as client:
        async with client.get(FORECAST_URL, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Погода недоступна")
            return await response.json()


async def current(point: louvre.Point | None = None) -> dict | None:
    try:
        result = await _fetch(point or louvre.garden())
        if any(result["current_units"][name] != unit for name, unit in UNITS.items()):
            raise ValueError("Неожиданные единицы измерения")
        return Current.model_validate(result["current"]).for_miniature()
    except (ClientError, OSError, ValueError, TypeError, KeyError):
        # Ошибка клиента может содержать URL с местом сада.
        log.warning("Погода сада недоступна")
        return None


async def conditions(point: louvre.Point) -> dict | None:
    weather = await current(point)
    if weather is None:
        return None
    month = datetime.fromisoformat(weather["local_time"]).month
    # Календарный сезон по местной дате. В модель не уходит даже полушарие.
    index = (month % 12) // 3
    if point.latitude < 0:
        index = (index + 2) % 4
    return {**weather, "season": ("зима", "весна", "лето", "осень")[index]}
