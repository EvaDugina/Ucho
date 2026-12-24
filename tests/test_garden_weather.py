"""Погода доступна только на этапе сочинения миниатюры."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import diary, llm, model_context, userctx
from bot.services import diary_delivery, garden_weather
from bot.voice_config import baseline


@pytest.mark.asyncio
async def test_weather_is_local_and_coordinates_never_reach_llm(as_user, weather_http, stub_completion, monkeypatch):
    root = userctx.user_root()
    (root / "_louvre.json").write_text('{"latitude": -34.617845, "longitude": -58.372345}')
    weather_http.data["current"]["comment"] = "Посторонняя строка"
    voice = baseline()
    voice.prompts["diary/miniature.md"] = "Опубликованная инструкция."
    monkeypatch.setattr(model_context, "published", lambda: voice)
    model = AsyncMock(side_effect=[{"invalid": True}, {"text": "Снег."}])
    stub_completion(model)
    assert await diary_delivery.margin(["Яблоко."]) == "Снег."
    assert weather_http.factory.call_args.kwargs["timeout"].total == 3
    weather_http.get.assert_called_once()
    args, kwargs = weather_http.get.call_args
    assert args == ("https://api.open-meteo.com/v1/forecast",) and not kwargs["allow_redirects"]
    assert kwargs["params"] == {
        "latitude": "45.44", "longitude": "12.33", "timezone": "auto",
        "current": "temperature_2m,apparent_temperature,precipitation,wind_speed_10m,weather_code,is_day",
        "temperature_unit": "celsius", "precipitation_unit": "mm", "wind_speed_unit": "ms",
    }
    assert model.await_count == 2
    for call in model.await_args_list:
        task, messages = call.args
        assert task == "miniature"
        assert messages[0]["content"].startswith("Опубликованная инструкция.")
        assert "garden_weather" in messages[0]["content"]
        payload = messages[1]["content"].removeprefix("<<<DATA\n").removesuffix("\nDATA>>>")
        assert json.loads(payload) == {"recent": ["Яблоко."], "garden_weather": {
            "local_time": "2026-12-12T17:15", "temperature_c": -2.4, "feels_like_c": -7.1,
            "precipitation_mm": 0.1, "wind_m_s": 3.2, "condition": "слабый снег", "is_day": False,
        }}


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["timeout", "status", "bad_json", "missing", "invalid", "time", "code", "units"])
async def test_weather_failure_never_blocks_miniature(as_user, weather_http, stub_completion, caplog, issue):
    response = weather_http.response
    if issue == "timeout":
        weather_http.get.side_effect = TimeoutError("https://api.open-meteo.com/?latitude=59.94")
    elif issue == "status":
        response.status = 429
    elif issue == "bad_json":
        response.json.side_effect = ValueError("bad json")
    elif issue == "missing":
        response.json.return_value = {}
    elif issue == "units":
        weather_http.data["current_units"]["wind_speed_10m"] = "km/h"
    else:
        weather_http.data["current"].update({
            "invalid": {"temperature_2m": float("nan")},
            "time": {"time": "чужой текст"},
            "code": {"weather_code": 999},
        }[issue])
    model = AsyncMock(return_value={"text": "На кухне остывает чай."})
    stub_completion(model)
    assert await diary_delivery.margin([]) == "На кухне остывает чай."
    assert model.await_count == 1 and "garden_weather" not in str(model.await_args)
    assert "59.94" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_weather_request_never_starts_llm(as_user, weather_http, stub_completion):
    model = AsyncMock()
    stub_completion(model)
    weather_http.get.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await diary_delivery.margin([])
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_deliveries_use_weather_only_for_new_miniatures(as_user, monkeypatch, weather_http):
    monkeypatch.setattr(diary_delivery, "OWNER_TELEGRAM_ID", as_user)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=44)))
    path = userctx.user_root() / "_diary_delivery.json"
    path.write_text('{"slots": {}, "next_margin": "2026-12-11"}')
    model = AsyncMock(side_effect=[{"text": text} for text in ["Роса.", "Дождь.", "Лёд."]])
    monkeypatch.setattr(llm, "diary_json", model)
    monkeypatch.setattr(diary, "weekly", AsyncMock(side_effect=[[], [{"text": "Вывод."}]]))
    for _ in range(2):
        await diary_delivery.send_manual_reply(bot, as_user, 12, kind="margins")
    assert json.loads(path.read_text())["next_margin"] == "2026-12-11"
    for day, hour in [(11, 19), (13, 10), (13, 10), (20, 10)]:
        await diary_delivery.dispatch(bot, now=datetime(2026, 12, day, hour, tzinfo=diary.MOSCOW))
    assert weather_http.get.call_count == model.await_count == 3
    for call in model.await_args_list:
        step, data = call.args
        assert step == "miniature" and data["garden_weather"]["condition"] == "слабый снег"
    assert "garden_weather" not in path.read_text()
    assert bot.send_message.await_count == 4


@pytest.mark.asyncio
async def test_invalid_saved_point_does_not_override_venice(as_user, weather_http):
    (userctx.user_root() / "_louvre.json").write_text('{"latitude": 200, "longitude": 20}')
    assert await garden_weather.current()
    assert weather_http.get.call_args.kwargs["params"]["latitude"] == "45.44"
