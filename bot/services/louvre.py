"""Место сада Лизы и разовое ожидание геолокации в личном чате."""
from __future__ import annotations

from time import time

from pydantic import BaseModel, ConfigDict, Field

from .. import model_context, request_runtime, userctx, vault
from ..atomic import atomic_write_json

SELECTION_SECONDS = 10 * 60


class Point(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, hide_input_in_errors=True)

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


PETERSBURG = Point(latitude=59.94, longitude=30.31)


def garden() -> Point:
    if (active := model_context.experiment.get()) is not None:
        point = getattr(active, "point", None)
        return point() if point else PETERSBURG
    try:
        return Point.model_validate_json((userctx.user_root() / "_louvre.json").read_bytes())
    except FileNotFoundError:
        return PETERSBURG


def begin_selection(bot_id: int, command_id: int) -> None:
    request_runtime.check()
    state = request_runtime.load_state()
    latest = request_runtime.bot_state(state, bot_id)["latest"]
    # Следующая принятая команда или запись целиком заменяет latest.
    if latest.get("id") == f"message:{command_id}":
        latest["louvre_until"] = time() + SELECTION_SECONDS
        request_runtime.save_state(state)


def select(bot_id: int, message_id: int, point: Point) -> bool | None:
    """True — сохранено, False — нет запроса, None — повтор Telegram update."""
    state = request_runtime.load_state()
    record = request_runtime.bot_state(state, bot_id)
    identity = f"message:{message_id}"
    if identity in record["seen"]:
        return None
    latest = record["latest"]
    if time() >= latest.get("louvre_until", 0):
        return False
    if message_id <= int(latest["id"].removeprefix("message:")):
        return False
    # Закрываем выбор до замены точки. Если запись состояния не удалась,
    # прежний сад останется на месте. Между операциями нет await.
    with vault.user_write("save garden location"):
        record["seen"].append(identity)
        del latest["louvre_until"]
        request_runtime.save_state(state)
        atomic_write_json(userctx.user_root() / "_louvre.json", point.model_dump())
    return True
