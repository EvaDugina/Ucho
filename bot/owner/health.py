"""Фактические события Telegram-бота без содержимого запросов и текстов ошибок."""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime

from .. import backup, config, telegram_ids, userctx
from ..atomic import atomic_write_json
from ..groups.state import MOSCOW

log = logging.getLogger(__name__)


def _path():
    return userctx.system_root() / ".ucho" / f"usage-{telegram_ids.current_bot_id()}.json"


def read():
    try:
        return json.loads(_path().read_text("utf-8"))
    except FileNotFoundError:
        return {}


def record(model, response=None, *, failure=False, cancelled=False, delivery=False, malformed=False, publication=None):
    # Ошибка счётчика не должна запускать повтор оплаченного запроса.
    try:
        data = read()
        now = int(time.time())
        data.setdefault("start", now)
        if publication is not None:
            # Без имён, идентификаторов групп и текстов черновика.
            targets = publication.recipients
            data["publication"] = dict(at=now, total=len(targets),
                                       delivered=sum(t["status"] == "done" for t in targets))
        elif delivery:
            data["delivery_error"] = now
        elif malformed:
            data["format_error"] = now
        else:
            usage = getattr(response, "usage", None)
            unit = getattr(usage, "cost_currency", None) or getattr(usage, "currency", None)
            if not isinstance(unit, str) or not unit.isascii() or not unit.isalpha() or len(unit) > 12:
                unit = "единица не указана"
            models = data.setdefault("providers", {}).setdefault(config.LLM_PROVIDER_NAME, {})
            stats = models.setdefault(model, {}).setdefault(unit, {
                "calls": 0, "failed": 0, "unknown": 0, "cost": 0.0, "cancelled": 0,
            })
            stats["calls"] += 1
            if cancelled:
                stats["cancelled"] += 1
            if failure:
                stats["failed"] += 1
                data["model_error"] = now
            cost = getattr(usage, "cost", None)
            if type(cost) in (float, int) and math.isfinite(cost) and cost >= 0:
                stats["cost"] += cost
            else:
                stats["unknown"] += 1
        atomic_write_json(_path(), data)
    except Exception as exc:
        log.warning("Статистика не обновлена (%s)", type(exc).__name__)


def _when(stamp):
    return datetime.fromtimestamp(stamp, MOSCOW).strftime("%d.%m.%Y %H:%M МСК") if stamp else "нет данных"


def _usage(data):
    # Старые суммы не приписываем провайдеру, выбранному после перезапуска.
    for model, values in data.get("models", {}).items():
        yield f"{model} · прежние данные без провайдера и единицы", values
    for provider, models in data.get("providers", {}).items():
        for model, units in models.items():
            for unit, values in units.items():
                yield f"{provider} · {model} · {unit}", values


def summary(runtime, book):
    try:
        data = read()
    except (OSError, ValueError):
        data = {}
    checked = backup.last_verified.get(config.BACKUP_PATH.resolve())
    failed = backup.last_failed.get(config.BACKUP_PATH.resolve())
    lines = ["Состояние бота", f"Провайдер · {config.LLM_PROVIDER_NAME}",
             f"Основная модель · {config.LLM_MODEL_PROCESS}",
             "Последняя проверенная копия · " + (_when(checked) if config.BACKUP_ENABLED else "копии отключены"),
             f"Последний сбой модели · {_when(data.get('model_error'))}",
             f"Ошибка формата · {_when(data.get('format_error'))}",
             f"Сбой доставки · {_when(data.get('delivery_error'))}"]
    if failed and config.BACKUP_ENABLED:
        lines.append(f"Сбой резервирования · {_when(failed)}")
    if last := data.get("publication"):
        lines.append(f"Последняя публикация · {_when(last['at'])}, доставлено {last['delivered']} из {last['total']}")
    if runtime:
        errors = [room.last_failure["at"] for room in runtime.rooms.values() if room.last_failure]
        lines.extend([f"Последний сбой группы · {_when(max(errors, default=None))}",
                      f"Недоступные архивы · {len(runtime.blocked)}",
                      f"Недоступные публикации · {book.unavailable}"])
    lines.append(f"Начало учёта · {_when(data.get('start'))}")
    for model, values in _usage(data):
        known = values["calls"] - values["unknown"]
        price = f"{values['cost']:.6f}" if known else "нет данных"
        lines.append(f"{model} · вызовов {values['calls']}, ошибок {values['failed']}, "
                     f"прервано {values.get('cancelled', 0)}\n"
                     f"Расход по данным провайдера · {price}, без цены {values['unknown']}")
    return "\n".join(lines)
