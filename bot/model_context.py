"""Настройки отдельного тестового запроса. Telegram использует настройки проекта."""
from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

from . import config
from .voice_config import original_prompt, published, telegram_edition

if TYPE_CHECKING:
    from .devweb.generation import Experiment

experiment: ContextVar[Experiment | None] = ContextVar("dev_experiment", default=None)


def minimal() -> bool:
    return config.TELEGRAM_MINIMAL and experiment.get() is None


def edition():
    active = experiment.get()
    if active:
        return active.edition
    return telegram_edition() if minimal() else published()


def read_prompt(path: str) -> str:
    if path in {"diary/diary-week.md", "diary/garden-weather.md"}:
        return original_prompt(path)
    return edition().prompts[path]
