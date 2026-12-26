"""Закрытые экраны. Период и фильтр принадлежат конкретной кнопке."""

from __future__ import annotations

import calendar
import hashlib
import os
from datetime import datetime, timedelta

from .. import backup, config
from ..services import apples
from ..services.session_messages import split_for_telegram
from . import economy, health
from .ledger import local, span
from .reports import SCOPES, Report
from .service import ALERTS

TITLES = {"stats": "📊 Статистика", "behavior": "🍎 Поведение Лизы", "money": "💰 Экономика"}
PERIODS = {
    "today": "Сегодня",
    "yesterday": "Вчера",
    "7": "7 дней",
    "30": "30 дней",
    "month": "Этот месяц",
    "all": "С начала учёта",
}


def summary(book, period="today"):
    now = book.now()
    report = Report(book, *span(now, period))
    return f"{report.audience(True)}\n\n{report.behavior(True)}\n\n{economy.budget(book, now)}"


class Dashboard:
    async def panel(self, text, *actions, widths=(2,)):
        return await self.ui.post(text, *actions, formatted=True, widths=widths)

    async def home(self):
        if not self.service:
            return await self.panel(
                "⚠️ Хранилище статистики недоступно. Отправки в беседы приостановлены.",
                ("🩺 Диагностика", self.status),
            )
        book = self.service.book
        trouble = len(self.service.uncertain())
        if self.runtime:
            trouble += len(self.publisher.pending()) + sum(
                (r.stage in {"pending", "uncertain"}) + len(r.unconfirmed) for r in self.rooms()
            )
        now = local(book.now())
        state = "🛠 Обслуживание" if book.epoch else "🟢 Бот работает"
        if book.stop:
            state += " · 🛑 Инициатива отключена"
        text = (
            f"🍎 Яблонная · Сегодня, {now:%d.%m.%Y} МСК\n{state}\n"
            f"🗓 Учёт с {local(book.start):%d.%m.%Y %H:%M} · Решений {trouble}\n\n"
            f"👥 Аудитория · без владельца\n{summary(book)}"
        )
        actions = [(title, self.screen, key) for key, title in TITLES.items()]
        actions.append(("🔔 Уведомления", self.alerts))
        if self.runtime:
            actions += [
                ("Беседы 💬", self.list_rooms),
                ("Режимы присутствия 🎛", self.list_rooms, True),
                (f"Требуют решения · {trouble}", self.queue),
            ]
        else:
            text += "\n\nРабота с беседами отключена в настройках."
            if trouble:
                actions.append((f"Требуют решения · {trouble}", self.inspect))
        await self.panel(
            text,
            *actions,
            ("⚙️ Система", self.system),
            ("Состояние бота 🩺", self.status),
            ("🔄 Обновить", self.home),
        )

    async def screen(self, section, period="today", scope=0, page=0):
        book = self.service.book
        start, end = span(book.now(), period)
        start = max(book.start, start)
        suffix = f"{local(start):%d.%m.%Y} — {local(end - 1):%d.%m.%Y} МСК"
        lines = [
            TITLES[section],
            SCOPES[scope],
            suffix if start < end else "До начала учёта · данных нет",
        ]
        if start == book.start:
            lines.append(f"🗓 Начало учёта · {local(start):%d.%m.%Y %H:%M}")
        if start < end:
            if section == "money":
                lines.append(economy.report(book, start, end, scope))
            else:
                report = Report(book, start, end, scope)
                if section == "stats":
                    lines.append(report.audience())
                else:
                    lines.extend([report.behavior(), "💬 Отклик в беседах\n" + report.feedback()])
        actions = [
            (("✓ " if k == scope else "") + v, self.screen, section, period, k)
            for k, v in SCOPES.items()
        ]
        actions += [
            ("📅 Период", self.periods, section, period, scope),
            ("🔄 Обновить", self.screen, section, period, scope),
        ]
        actions += [
            (title, self.screen, key, period, scope)
            for key, title in TITLES.items()
            if key != section
        ]
        if section == "money":
            actions.append(("⚙️ Тарифы и лимиты", self.finance))
        pages = split_for_telegram("\n\n".join(lines), limit=3200)
        page = min(page, len(pages) - 1)
        text = pages[page]
        if len(pages) > 1:
            text = f"{TITLES[section]} · {page + 1} из {len(pages)}\n" + text
            if page:
                actions.append(("← Назад", self.screen, section, period, scope, page - 1))
            if page + 1 < len(pages):
                actions.append(("Ещё →", self.screen, section, period, scope, page + 1))
        await self.panel(text, *actions, ("🏠 Главное меню", self.home), widths=(3, 2, 2, 1))

    async def periods(self, section, period, scope):
        actions = [(title, self.screen, section, key, scope) for key, title in PERIODS.items()]
        await self.panel(
            "📅 Период · Москва",
            *actions,
            ("🗓 Свои даты", self.dates, section, period, scope),
            ("Назад", self.screen, section, period, scope),
        )

    async def dates(self, section, period, scope, month=None, first=None):
        today = local(self.service.book.now()).date()
        month = month or today.replace(day=1)
        args = section, period, scope
        prev = (month - timedelta(days=1)).replace(day=1)
        nxt = (month + timedelta(days=32)).replace(day=1)
        actions = []
        for title, d in [
            ("« Год", month.replace(year=month.year - 1)),
            ("‹", prev),
            ("›", nxt),
            ("Год »", month.replace(year=month.year + 1)),
        ]:
            actions.append(
                (title, self.dates, *args, d if 2000 <= d.year and d <= today else month, first)
            )
        title = "Начало" if not first else f"С {first:%d.%m.%Y} · выбери конец"
        for week in calendar.Calendar().monthdayscalendar(month.year, month.month):
            for num in week:
                d = month.replace(day=num or 1)
                if not num or d > today or (first and d < first):
                    actions.append(("·", self.dates, *args, month, first))
                elif not first:
                    actions.append((str(num), self.dates, *args, month, d))
                else:
                    actions.append((str(num), self.screen, section, (first, d), scope))
        await self.panel(
            f"📅 {month:%m.%Y} · {title}\nПн  Вт  Ср  Чт  Пт  Сб  Вс",
            *actions,
            ("Сбросить", self.dates, *args),
            ("Отмена", self.screen, *args),
            widths=(4, 7),
        )

    async def finance(self):
        book = self.service.book
        unit, day, month = book.setting("limits", ["—", "0", "0"])
        with book.db() as db:
            rates = db.execute("SELECT * FROM rates ORDER BY since DESC LIMIT 12").fetchall()
        lines = [
            "💰 Тарифы и лимиты",
            f"День · {day} {unit}   Месяц · {month} {unit}",
            "При достижении лимита Лиза продолжит работу.",
            "🧮 Последние ставки за миллион токенов · вход / выход",
        ]
        for r in rates:
            lines.append(
                f"{r['provider']} · {r['model']} · {r['incoming']} / {r['outgoing']} {r['unit']} · с {local(r['since']):%d.%m.%Y %H:%M}"
            )
        levels = book.setting("levels", [80, 100])
        await self.panel(
            "\n".join(lines),
            ("Тариф", self.prompt, "rate"),
            ("Лимиты", self.prompt, "limits"),
            ("🔔 " + " · ".join(f"{v}%" for v in levels), self.levels, levels),
            ("Назад", self.screen, "money"),
        )

    async def levels(self, old):
        self.service.book.set("levels", [80, 100] if 50 in old else [50, 80, 100])
        await self.finance()

    async def prompt(self, kind):
        example = {
            "rate": "Модель, единица и цены за миллион входных и выходных токенов через пробел.\n"
            "В начале можно уточнить провайдера AITunnel или OpenRouter, в конце — дату ДД.ММ.ГГГГ. "
            "Без даты тариф действует с этого момента. Записанные расходы сохраняются.\n"
            f"Пример для {config.LLM_PROVIDER_NAME}\n{config.LLM_MODEL_PROCESS} USD 0.5 2",
            "limits": "Единица, сумма за день и за месяц. Ноль выключает порог.\nПример · USD 1 20",
            "time": "Время по Москве в формате ЧЧ:ММ. Пример · 09:00",
        }[kind]
        mid = await self.ui.post("Ответь на это сообщение. " + example, reply=True)
        self.inputs = {mid: kind}

    async def save_input(self, kind, value):
        try:
            if kind == "time":
                self.service.book.set(
                    "time", datetime.strptime(value.strip(), "%H:%M").strftime("%H:%M")
                )
                return await self.alerts()
            economy.configure(self.service.book, kind, value)
        except ValueError:
            return await self.prompt(kind)
        await self.finance()

    async def alerts(self, key=None):
        book = self.service.book
        if key:
            book.set("alert:" + key, not book.setting("alert:" + key, True))
        actions = [
            (("✅ " if book.setting("alert:" + k, True) else "▫️ ") + name, self.alerts, k)
            for k, name in ALERTS.items()
        ]
        await self.panel(
            "🔔 Уведомления\nСобытия приходят сразу. Сводки за вчера и по понедельникам за неделю."
            "\n👥 Новые беседы приходят сразу вместе с заявкой на одобрение.",
            *actions,
            ("🕘 " + book.setting("time", "09:00") + " МСК", self.prompt, "time"),
            ("Назад", self.home),
        )

    async def system(self, info=""):
        book = self.service.book
        edition = hashlib.sha256(apples.active_edition().model_dump_json().encode()).hexdigest()[
            :12
        ]
        version = os.environ.get("UCHO_VERSION") or "метка не задана"
        size = sum(
            p.stat().st_size for p in book.root.rglob("*") if not p.is_symlink() and p.is_file()
        )
        with book.db() as db:
            n = db.execute(
                "SELECT count(*) FROM queue WHERE state IN ('waiting','preparing','sending')"
            ).fetchone()[0]
        if self.runtime:
            n += sum(len(r.replies) + bool(r.automatic) for r in self.runtime.rooms.values())
        message = (
            f"⚙️ Система · {version}\n📖 Инструкции · {edition}\n"
            f"⏱ В работе · {timedelta(seconds=book.now() - book.started)}\n"
            f"🗄 Хранилище · {size / 1048576:.2f} МиБ\n📥 Очередь · {n}\n"
            f"💾 Проверенная копия · {health._when(backup.last_verified.get(config.BACKUP_PATH.resolve()))}"
            f"\n⚠️ Не подтверждено · {len(self.service.uncertain())}\n{info}"
        )
        await self.panel(
            message,
            (
                "▶️ Включить инициативу" if book.stop else "🛑 Стоп инициативы",
                self.toggle,
                "stop",
                not book.stop,
            ),
            (
                "🟢 Завершить обслуживание" if book.epoch else "🛠 Начать обслуживание",
                self.toggle,
                "maintenance",
                not book.epoch,
            ),
            ("💾 Создать копию", self.copy),
            ("⚠️ Проверить доставки", self.inspect),
            ("Назад", self.home),
            widths=(1,),
        )

    async def inspect(self):
        items = self.service.uncertain()
        kinds = {
            "group": "Возвращение в беседу",
            "dm": "Личный ответ",
            "stub": "Заготовка",
            "alert": "Уведомление",
            "digest": "Сводка",
        }

        def label(r):
            state = "Сбой" if r["state"] == "failed" else "Проверить"
            return f"{state} · {kinds.get(r['kind'], 'Доставка')} №{r['id']}"

        await self.ui.listing(
            "Проверь спорные доставки. Закрытие не повторяет отправку."
            if items
            else "Нет спорных доставок.",
            [(label(r), self.resolve, r["key"]) for r in items],
            footer=[("Назад", self.system)],
        )

    async def resolve(self, key):
        row = next((r for r in self.service.uncertain() if r["key"] == key), None)
        if not row:
            return await self.inspect()
        failed = row["state"] == "failed"
        actions = []
        if failed and row["kind"] in {"group", "dm"} and not self.service.book.epoch:
            actions.append(("Повторить подготовку", self.retry, key))
        await self.panel(
            "⚠️ Не удалось подготовить ответ."
            if failed
            else "⚠️ Результат отправки неизвестен. Проверь доставку перед закрытием.",
            *actions,
            ("Закрыть без повтора", self.dismiss, key),
            ("Назад", self.inspect),
        )

    async def retry(self, key):
        if not self.service.book.epoch:
            self.service.away.state(key, "failed", "waiting")
        await self.inspect()

    async def dismiss(self, key):
        with self.service.book.db() as db:
            db.execute(
                "UPDATE queue SET state='skipped' WHERE state IN ('unknown','failed') AND key=?",
                (key,),
            )
        await self.inspect()

    async def toggle(self, name, enabled):
        await self.service.toggle(name, enabled)
        await self.system("✅ Режим изменён")

    async def copy(self):
        if self.service.copying:
            return await self.system("Копирование уже запущено.")
        self.service.copying = True
        try:
            await self.ui.post("💾 Создаю и проверяю копию…")
            from ..scheduler import _make_backup

            ok = await _make_backup(manual=True, service=self.service)
        finally:
            self.service.copying = False
        await self.system("✅ Копия проверена" if ok else "⚠️ Не удалось создать копию")
