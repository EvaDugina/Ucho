"""Закрытые экраны. Период и фильтр принадлежат конкретной кнопке."""

from __future__ import annotations

import calendar
import hashlib
import os
from datetime import datetime, timedelta

from .. import backup, config
from ..services import apples, dialogue_pause
from ..services.session_messages import split_for_telegram
from . import contacts, economy, health
from .compose import Unavailable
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
    def require_owner(self):
        if not self.chief:
            raise Unavailable("Только для владельца.")

    def pref(self, name, default):
        if self.chief:
            return self.service.book.setting(name, default)
        g = self.service.directory.get(self.ui.owner)
        if not g:
            raise Unavailable("Доступ закрыт.")
        return g.time if name == "time" else name.removeprefix("alert:") not in g.muted

    def updates_panel(self, handler):
        # На том же экране бывают переходы к тарифам и решениям. Только просмотр
        # обновляет карточку, не закрывая её до получения новых данных.
        return handler in (self.overview, self.users, self.screen, self.periods, self.dates)

    async def delegate_home(self, replace):
        book = self.service.book
        grant = self.service.directory.get(self.ui.owner)
        if not grant:
            return
        now = local(book.now())
        lines = [f"🍎 Яблонная · Сегодня, {now:%d.%m.%Y} МСК", f"👤 {grant.name}"]
        report = Report(book, *span(book.now()), grant=grant)
        if grant.allows("stats"):
            lines.append(report.audience(True))
        if grant.allows("behavior"):
            lines.append(report.behavior(True))
        if grant.allows("money"):
            lines.append(economy.budget(book, book.now()))
        actions = [(title, self.screen, key) for key, title in TITLES.items() if grant.allows(key)]
        actions.append(("🔔 Уведомления", self.alerts))
        if self.runtime:
            actions.append(("Беседы 💬", self.list_rooms))
            if any(grant.allows("mode", r.chat) for r in self.rooms()):
                actions.append(("Режимы присутствия 🎛", self.list_rooms, True))
            actions.append((f"Требуют решения · {len(self.publisher.pending())}", self.queue))
        await self.panel("\n\n".join(lines), *actions, ("🔄 Обновить", self.overview), replace=replace)

    async def panel(self, text, *actions, widths=(2,), replace=None):
        return await self.ui.post(text, *actions, formatted=True, widths=widths, replace=replace)

    async def home(self):
        if self.channels:
            await self.channels.cancel_pick()
        if self.team:
            await self.ui.close("team")
            self.team.screen = self.team.request = None
        await self.overview()

    async def overview(self, *, replace=None):
        if not self.chief:
            return await self.delegate_home(replace)
        if not self.service:
            return await self.panel(
                "⚠️ Хранилище статистики недоступно. Отправки в беседы приостановлены.",
                ("🩺 Диагностика", self.status),
            )
        book = self.service.book
        trouble = sum(1 for _ in dialogue_pause.active(self.ui.bot.id))
        trouble += len(self.service.uncertain()) + sum(
            bool(g.uid) for g in self.team.directory.pending().values())
        if self.runtime:
            trouble += sum(c.stage == "pending" for c in self.runtime.channels.values())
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
        actions += [("🔔 Уведомления", self.alerts), ("👤 Пользователи", self.users),
                    ("👥 Администраторы", self.team.home)]
        if self.runtime:
            actions += [
                ("Беседы 💬", self.list_rooms),
                ("Каналы 📢", self.channels.menu),
                ("Подключить канал", self.channels.pick),
                ("Режимы присутствия 🎛", self.list_rooms, True),
                (f"Требуют решения · {trouble}", self.queue),
            ]
        else:
            text += "\n\nРабота с беседами отключена в настройках."
            if trouble:
                actions.append((f"Требуют решения · {trouble}", self.queue))
        await self.panel(
            text,
            *actions,
            ("⚙️ Система", self.system),
            ("Состояние бота 🩺", self.status),
            ("🔄 Обновить", self.overview),
            replace=replace,
        )

    async def users(self, section="all", page=0, *, lookup=True, replace=None):
        self.require_owner()
        book = self.service.book
        # Перечитываем действующие согласия. В кнопках нет ни имён, ни снимка списка.
        users = contacts.roster(book)
        active = sum(person.status == "active" for person in users.values())
        started = sum(bool(person.started) for person in users.values())
        selected = [uid for uid, person in users.items() if section in ("all", person.status)]
        total = len(selected)
        size = 12
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages - 1)
        start = page * size
        visible = selected[start:start + size]
        if lookup and await contacts.fill_missing(self.ui.bot, book, {uid: users[uid].sources for uid in visible}):
            return await self.users(section, page, lookup=False, replace=replace)
        lines = [
            f"👤 Пользователи · {len(users)}",
            f"Нажали /start · {started}",
            f"Из них активны · {active} из {started}",
            f"Неактивны · {started - active} из {started}",
            f"Без /start · {len(users) - started}",
            "",
            f"{contacts.FILTERS[section]} · {total}",
        ]
        if pages > 1:
            lines.append(f"Страница {page + 1} из {pages}")
        if not total:
            lines.append("Пользователей пока нет.")
        for uid in visible:
            lines.append(contacts.label(uid, contacts.latest(book, uid, users[uid].sources)))
        actions = [(("✓ " if key == section else "") + title, self.users, key)
                   for key, title in contacts.FILTERS.items()]
        if page:
            actions.append(("← Назад", self.users, section, page - 1))
        if page + 1 < pages:
            actions.append(("Ещё →", self.users, section, page + 1))
        await self.panel("\n".join(lines), *actions, ("🔄 Обновить", self.users, section, page),
                         ("В меню", self.home), replace=replace)

    def require_report(self, section, scope):
        if not self.can(section) or (scope != 0 and not self.can("own")):
            raise Unavailable("Отчёт недоступен.")

    async def screen(self, section, period="today", scope=0, page=0, *, replace=None):
        self.require_report(section, scope)
        book = self.service.book
        grant = None if self.chief else self.service.directory.get(self.ui.owner)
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
                report = Report(book, start, end, scope, grant=grant)
                if section == "stats":
                    lines.append(report.audience())
                else:
                    lines.extend([report.behavior(), "💬 Отклик в беседах\n" + report.feedback()])
        actions = [
            (("✓ " if k == scope else "") + v, self.screen, section, period, k)
            for k, v in SCOPES.items() if k == 0 or self.can("own")
        ]
        actions += [
            ("📅 Период", self.periods, section, period, scope),
            ("🔄 Обновить", self.screen, section, period, scope, page),
        ]
        actions += [
            (title, self.screen, key, period, scope)
            for key, title in TITLES.items()
            if key != section and self.can(key)
        ]
        if section == "money" and self.chief:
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
        await self.panel(text, *actions, ("🏠 Главное меню", self.home), widths=(3, 2, 2, 1), replace=replace)

    async def periods(self, section, period, scope, *, replace=None):
        self.require_report(section, scope)
        actions = [(title, self.screen, section, key, scope) for key, title in PERIODS.items()]
        await self.panel(
            "📅 Период · Москва",
            *actions,
            ("🗓 Свои даты", self.dates, section, period, scope),
            ("Назад", self.screen, section, period, scope),
            replace=replace,
        )

    async def dates(self, section, period, scope, month=None, first=None, *, replace=None):
        self.require_report(section, scope)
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
            replace=replace,
        )

    async def finance(self):
        self.require_owner()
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
        self.require_owner()
        self.service.book.set("levels", [80, 100] if 50 in old else [50, 80, 100])
        await self.finance()

    async def prompt(self, kind):
        if kind != "time":
            self.require_owner()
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
                clock = datetime.strptime(value.strip(), "%H:%M").strftime("%H:%M")
                if self.chief:
                    self.service.book.set("time", clock)
                else:
                    self.service.directory.preferences(self.ui.owner, clock=clock)
                return await self.alerts()
            self.require_owner()
            economy.configure(self.service.book, kind, value)
        except ValueError:
            return await self.prompt(kind)
        await self.finance()

    async def alerts(self, key=None):
        book = self.service.book
        labels = ALERTS
        if not self.chief:
            grant = self.service.directory.get(self.ui.owner)
            if not grant:
                return
            grant.muted = []
            labels = {k: name for k, name in ALERTS.items()
                      if (k == "rights" and any(grant.allows("rights", c) for c in grant.rooms))
                      or grant.subscribed(k)}
        if key and key in labels:
            if self.chief:
                book.set("alert:" + key, not book.setting("alert:" + key, True))
            else:
                self.service.directory.preferences(self.ui.owner, topic=key)
        actions = [
            (("✅ " if self.pref("alert:" + k, True) else "▫️ ") + name, self.alerts, k)
            for k, name in labels.items()
        ]
        await self.panel(
            "🔔 Уведомления\nСобытия приходят сразу. Сводки за вчера и по понедельникам за неделю."
            + ("\n👥 Новые беседы приходят сразу вместе с заявкой на одобрение." if self.chief else ""),
            *actions, ("🕘 " + self.pref("time", "09:00") + " МСК", self.prompt, "time"),
            ("Назад", self.home),
        )

    async def system(self, info=""):
        self.require_owner()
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
                book.epoch,
            ),
            ("💾 Создать копию", self.copy),
            ("⚠️ Проверить доставки", self.inspect),
            ("Назад", self.home),
            widths=(1,),
        )

    async def inspect(self):
        self.require_owner()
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
        self.require_owner()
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
        self.require_owner()
        if not self.service.book.epoch:
            self.service.away.state(key, "failed", "waiting")
        await self.inspect()

    async def dismiss(self, key):
        self.require_owner()
        with self.service.book.db() as db:
            db.execute(
                "UPDATE queue SET state='skipped' WHERE state IN ('unknown','failed') AND key=?",
                (key,),
            )
        await self.inspect()

    async def toggle(self, name, enabled, epoch=None):
        self.require_owner()
        await self.service.toggle(name, enabled, expected_epoch=epoch)
        await self.system("✅ Режим изменён")

    async def copy(self):
        self.require_owner()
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
