"""Деньги считаем по попыткам клиента. Пропуски цены не превращаются в нули."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .. import config
from .ledger import encode, get, local, notice, operation, put, span
from .reports import LABELS

ZERO = Decimal(0)
STEPS = {
    "lisa_memory": "Память и сжатие",
    "lisa_choose": "Выбор настроения",
    "group_choice": "Выбор адресата",
    "lisa_dialogue": "Разговор",
    "lisa_reaction": "Реплика",
    "lisa_poem": "Стихотворение",
    "lisa_entry": "Дневник",
    "lisa_question": "Вопрос",
    "lisa_thought": "Мысль вслух",
    "lisa_waiting": "Находка",
    "generation": "Генерация",
}


def money(value):
    try:
        value = Decimal(str(value).replace(",", "."))
        if value.is_finite() and 0 <= value <= 10**12 and value.as_tuple().exponent >= -18:
            return value
    except InvalidOperation:
        pass
    raise ValueError("Нужна неотрицательная сумма")


def unit_name(value):
    if isinstance(value, str) and re.fullmatch("[A-Za-z]{1,12}", value):
        return value.upper()
    return "?"


def show(amount):
    return format(amount, ".8f").rstrip("0").rstrip(".").replace(".", ",") or "0"


def configure(book, kind, value):
    parts = value.split()
    if kind == "rate":
        provider = config.LLM_PROVIDER_NAME
        if parts and parts[0] in ("AITunnel", "OpenRouter") and len(parts) >= 5:
            provider = parts.pop(0)
        since = book.now()
        if len(parts) == 5:
            day = datetime.strptime(parts.pop(), "%d.%m.%Y").date()
            since = span(since, (day, day))[0]
        model, unit, incoming, outgoing = parts
        if not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,140}", model) or unit_name(unit) == "?":
            raise ValueError
        with book.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO rates VALUES(?,?,?,?,?,?)",
                (
                    provider,
                    model,
                    since,
                    unit_name(unit),
                    str(money(incoming)),
                    str(money(outgoing)),
                ),
            )
    else:
        unit, day, month = parts
        if unit_name(unit) == "?":
            raise ValueError
        book.set("limits", [unit_name(unit), str(money(day)), str(money(month))])


def charge(requested, response=None, status="ok"):
    bound = operation.get()
    if not bound:
        return
    service, command, own, op = bound
    book = service.book
    task = service.step.get()
    provider = config.LLM_PROVIDER_NAME
    model = getattr(response, "model", None)
    if not isinstance(model, str) or not model:
        model = requested
    usage = getattr(response, "usage", None)
    unit = unit_name(getattr(usage, "cost_currency", None) or getattr(usage, "currency", None))
    tokens = [getattr(usage, name, None) for name in ("prompt_tokens", "completion_tokens")]
    tokens = [v if type(v) is int and 0 <= v < 2**53 else None for v in tokens]
    price = getattr(usage, "cost", None)
    now = book.now()
    tariff = ""
    with book.db() as db:
        rate = db.execute(
            "SELECT * FROM rates WHERE provider=? AND model=? AND since<=? ORDER BY since DESC LIMIT 1",
            (provider, model, now),
        ).fetchone()
        try:
            amount = money(price)
            origin = "provider"
        except ValueError:
            amount, origin = None, "unknown"
            if rate and None not in tokens:
                amount = (
                    tokens[0] * Decimal(rate["incoming"]) + tokens[1] * Decimal(rate["outgoing"])
                ) / 10**6
                unit, origin = rate["unit"], "rate"
                tariff = encode(dict(rate))
            elif rate and Decimal(rate["incoming"]) == Decimal(rate["outgoing"]):
                total = getattr(usage, "total_tokens", None)
                if type(total) is int and 0 <= total < 2**53:
                    amount = total * Decimal(rate["incoming"]) / 10**6
                    unit, origin = rate["unit"], "rate"
                    tariff = encode(dict(rate))
        entry = db.execute(
            "INSERT INTO charges VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                now,
                op,
                own,
                command,
                task,
                provider,
                requested,
                model,
                *tokens,
                str(amount) if amount is not None else None,
                unit,
                origin,
                status,
                tariff,
            ),
        )
        if amount is not None:
            thresholds(db, now, unit)
        service.attempt.set(entry.lastrowid)


def malformed():
    bound = operation.get()
    if not bound:
        return
    service, _, _, op = bound
    with service.book.db() as db:
        db.execute(
            "UPDATE charges SET status='malformed' WHERE id=? AND op=?", (service.attempt.get(), op)
        )


def thresholds(db, now, unit):
    currency, day, month = get(db, "limits", ["?", "0", "0"])
    if currency != unit:
        return
    reached = []
    for period, limit, name in [
        ("today", Decimal(day), "Сегодня"),
        ("month", Decimal(month), "За месяц"),
    ]:
        if not limit:
            continue
        start, end = span(now, period)
        rows = db.execute(
            "SELECT amount FROM charges WHERE unit=? AND at>=? AND at<? AND amount IS NOT NULL",
            (unit, start, end),
        )
        total = sum((Decimal(row[0]) for row in rows), ZERO)
        key = f"limit:{unit}:{period}:{start}"
        last = get(db, key, 0)
        percent = total * 100 / limit
        passed = [v for v in get(db, "levels", [80, 100]) if last < v <= percent]
        if passed:
            put(db, key, max(passed))
            reached.append(f"{name} · {show(total)} из {show(limit)} {unit} ({int(percent)}%)")
    if reached:
        n = db.execute("SELECT max(id) FROM charges").fetchone()[0]
        notice(db, f"limit:{n}", "budget", lines=reached)


def costs(book, start, end, scope=-1):
    with book.db() as db:
        rows = db.execute(
            "SELECT * FROM charges WHERE at>=? AND at<? AND (?=-1 OR own=?)",
            (start, end, scope, scope),
        ).fetchall()
    return rows


def totals(rows):
    sums = defaultdict(lambda: [ZERO, ZERO])
    missing = 0
    for row in rows:
        if row["amount"] is None:
            missing += 1
        else:
            sums[row["unit"]][row["origin"] == "rate"] += Decimal(row["amount"])
    return sums, missing


def amounts(rows):
    sums, missing = totals(rows)
    text = " · ".join(
        f"{'≈ ' if est else ''}{show(real + est)} {unit}" for unit, (real, est) in sums.items()
    )
    return (text or "—") + (f" · ❔ без оценки {missing}" if missing else "")


def budget(book, now):
    unit, day, month = book.setting("limits", ["?", "0", "0"])
    lines = ["💰 Бюджет · все вызовы"]
    for period, limit, title in [("today", day, "Сегодня"), ("month", month, "Месяц")]:
        start, end = span(now, period)
        rows = costs(book, start, end)
        sums, missing = totals(rows)
        total = sum(sums[unit]) if unit in sums else ZERO
        detail = amounts(rows) if rows else "вызовов нет"
        if Decimal(limit):
            detail += f" / {limit} {unit} ({int(total * 100 / Decimal(limit))}%)"
        lines.append(f"{title} · {detail}")
    if book.setting("gap"):
        lines.append("⚠️ После восстановления данные могут быть неполными")
    return "\n".join(lines)


def report(book, start, end, scope):
    rows = costs(book, start, end, scope)
    sums, missing = totals(rows)
    lines = [
        f"🧾 Вызовов · {len(rows)}",
        f"⚠️ Ошибок · {sum(r['status'] == 'failed' for r in rows)}"
        f"   Ошибок формата · {sum(r['status'] == 'malformed' for r in rows)}"
        f"   Прервано · {sum(r['status'] == 'cancelled' for r in rows)}",
        f"🔢 Токены · вход {sum(r['inputs'] or 0 for r in rows)}   выход {sum(r['outputs'] or 0 for r in rows)}",
    ]
    absent = sum(r["inputs"] is None or r["outputs"] is None for r in rows)
    if absent:
        lines.append(f"Без полных данных о токенах · {absent}")
    for label, statuses in [
        ("Ошибочные попытки", ("failed", "malformed")),
        ("Прерванные", ("cancelled",)),
    ]:
        attempts = [r for r in rows if r["status"] in statuses]
        if attempts:
            lines.append(label + " · " + amounts(attempts))
    for unit, (real, est) in sums.items():
        lines.extend([f"Провайдер · {show(real)} {unit}", f"По тарифу · ≈ {show(est)} {unit}"])
    lines.append(f"Итого по {len(rows) - missing} из {len(rows)} вызовов · " + amounts(rows))
    if missing or "?" in sums:
        lines.append(
            "⚠️ Данные неполные. Фактические расходы могут быть выше. ? — единица не указана"
        )
    for kind, title in [
        ("command", "📋 По командам"),
        ("task", "⚙️ По шагам"),
        ("model", "🧠 По моделям"),
    ]:
        groups = defaultdict(list)
        for row in rows:
            key = row[kind]
            if kind == "model":
                key = row["provider"] + " · " + key
            elif kind == "task":
                key = STEPS.get(key, key)
            else:
                key = LABELS.get(key, key)
            groups[key].append(row)
        if groups:
            lines.append("\n" + title)
        for key, items in sorted(groups.items()):
            count = len({item["op"] for item in items})
            lines.append(f"{key} · {len(items)} выз. · {amounts(items)}")
            if kind == "command":
                means = [f"{show((a + b) / count)} {u}" for u, (a, b) in totals(items)[0].items()]
                if means:
                    lines.append(f"↳ На запрос ({count}) · " + " · ".join(means))
    now = book.now()
    today = span(now)[0]
    month = span(now, "month")[0]
    first = max(month, span(book.start)[0] + (86400 if book.start > span(book.start)[0] else 0))
    days = (today - first) // 86400
    lines.append("\n📈 Прогноз общего расхода за месяц")
    if days > 0:
        from calendar import monthrange

        past, unknown = totals(costs(book, first, today))
        length = monthrange(local(now).year, local(now).month)[1]
        lines.append(f"По полным дням · {days}")
        lines.extend(f"≈ {show((a + b) * length / days)} {u}" for u, (a, b) in past.items())
        if unknown or not past:
            lines.append("Недостаточно данных для точного прогноза")
    else:
        lines.append("Пока нет полного дня")
    lines.append(budget(book, now))
    return "\n".join(lines)
