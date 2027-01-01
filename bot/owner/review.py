"""Одну заявку видят автор и владелец. У каждого свой чат и свои одноразовые кнопки."""

from __future__ import annotations

import logging
from copy import deepcopy

from .. import config, lisa_mode
from ..groups.state import token
from ..services import war_voice
from . import compose, delivery
from .access import ROLES, profile
from .compose import Unavailable
from .publications import PUBLISHING, REVIEW, destination, eligible, publishable
from .ui import Panels

log = logging.getLogger(__name__)
FIELDS = ("text", "entities", "manual_text", "source_mode", "mask", "manual_mask", "edit", "wartime")


class Review:
    @property
    def chief(self):
        return self.ui.owner == config.OWNER_TELEGRAM_ID

    def grant(self, item):
        if not item.identity:
            return None
        grant = profile(self.ui.bot, item.owner)
        if grant and grant.identity == item.identity and item.mode != "war":
            return grant
        return None

    def permitted(self, item, key, target):
        if not item.identity:
            return self.chief and item.owner == self.ui.owner
        grant = self.grant(item)
        return bool(grant and grant.permits_target(item, key, target))

    def has(self, item, key):
        if not item.identity:
            return self.chief and item.owner == self.ui.owner
        grant = self.grant(item)
        if not grant:
            return False
        targets = [t for t in item.recipients if not t.get("revoked")]
        # Текст общий. Изменять его можно только с разрешения во всех оставшихся беседах.
        checks = (grant.permits_target(item, key, t) for t in targets)
        return bool(targets) and (all(checks) if key in {"generate", "edit"} else any(checks))

    def visible(self, item):
        if item.stage == REVIEW:
            return (self.chief or item.owner == self.ui.owner) and self.has(item, "submit")
        if item.stage == PUBLISHING:
            return (
                self.chief
                if item.via_review or not self.has(item, item.permission)
                else item.owner == self.ui.owner
            )
        return item.owner == self.ui.owner and (self.chief or self.grant(item) is not None)

    def restrict(self, uid):
        # При возврате старых полномочий пропущенные получатели не оживают.
        for item in list(self.book.items.values()):
            if uid != item.owner or not item.identity or not self.book.current(item):
                continue
            for target in item.recipients:
                ok = self.permitted(item, item.permission, target)
                if item.stage == "draft" and not item.everyone:
                    ok |= self.permitted(item, "submit", target)
                if not ok:
                    target["revoked"] = True
            if item.stage != PUBLISHING and (
                all(t.get("revoked") for t in item.recipients)
                or (item.refs and not self.has(item, "generate"))
            ):
                self.book.discard(item)
            else:
                self.book.save(item)

    def check_action(self, item, action):
        if not self.visible(item):
            raise Unavailable("Заявка недоступна.")
        if item.stage == REVIEW:
            if not self.chief or action not in {
                "open",
                "send",
                "ask_edit",
                "ask_replace",
                "replace",
                "edit",
                "ask_return",
                "return",
                "reject",
            }:
                raise Unavailable("Заявка уже на согласовании.")
            return
        if item.stage == PUBLISHING:
            if action in {"ask_replace", "replace"} and self.can_correct(item):
                return
            if delivery.needs_correction(item) and action in {"resume", "retry", "again"}:
                raise Unavailable("Сначала исправь оформление и подтверди новый предпросмотр.")
            if action not in {
                "open",
                "cancel",
                "resolve",
                "retry",
                "resume",
                "again",
                "seen",
                "skip",
            }:
                raise Unavailable("Публикация уже запущена.")
            return
        key = {
            "ask_custom": "edit",
            "custom": "edit",
            "address": "edit",
            "ask_edit": "edit",
            "ask_replace": "edit",
            "edit": "edit",
            "replace": "edit",
            "repeat_edit": "edit",
            "send": item.permission,
            "submit": "submit",
        }.get(action)
        if action not in {"cancel", "open"} and not self.has(item, key or "generate"):
            raise Unavailable("Право на это действие отозвано.")
        if action in {"edit", "repeat_edit"} and not self.has(item, "generate"):
            raise Unavailable("Недоступна генерация.")
        if action == "send" and item.via_review:
            raise Unavailable("Нужно согласование владельца.")
        if action == "submit" and (self.chief or (item.everyone and not item.via_review)):
            raise Unavailable("Создай заявку заново.")

    def can_correct(self, item):
        if not delivery.needs_correction(item) or any(t["status"] == "unknown" for t in item.recipients):
            return False
        return (self.chief and item.via_review and self.has(item, "submit")
                or self.ui.owner == item.owner and self.has(item, "edit"))

    async def inform(self, item, text, *, owner=False):
        if not owner and not self.grant(item):
            return
        uid = config.OWNER_TELEGRAM_ID if owner else item.owner
        try:
            await Panels(self.ui.bot, self.ui.store, uid).post(
                f"📩 {delivery.identity(item)}\n{text}", formatted=True
            )
        except Exception as exc:
            log.warning("Не доставлен статус заявки (%s)", type(exc).__name__)

    async def submit(self, item):
        if not item.frozen or not publishable(item.text):
            raise Unavailable("Нужен актуальный предпросмотр.")
        await compose.snapshot(self.runtime, item)
        if not self.book.current(item) or not self.has(item, "submit"):
            raise Unavailable("Заявка недоступна.")
        item.submitted = {k: getattr(item, k) for k in FIELDS}
        item.via_review = True
        item.stage, item.review_id = REVIEW, token()
        item.captured = True
        item.comment = ""
        self.book.save(item)
        self.book.stop_selection(item)
        try:
            await self.runtime.admin.publisher.review_card(item)
        except Exception as exc:
            if delivery.format_rejected(exc) and self.book.current(item) and item.stage == REVIEW:
                self.reset_review(item)
                self.book.save(item)
                return await self.format_error(item, "replace")
            log.warning("Карточка доступна из очереди (%s)", type(exc).__name__)
        if self.book.current(item) and item.stage == REVIEW:
            await self.status_card(item)

    async def status_card(self, item):
        if not item.review_id:
            # Владелец исправляет остаток уже начатой рассылки.
            return await self.ui.post(f"📩 На повторном согласовании · {delivery.identity(item)}")
        await self.ui.post(
            f"📩 На согласовании · {delivery.identity(item)}",
            ("Отозвать и доработать", self.withdraw, item.id, item.review_id),
        )

    async def withdraw(self, pid, review_id):
        item = self.book.items.get(pid)
        if (
            item
            and self.book.current(item)
            and item.owner == self.ui.owner
            and item.stage == PUBLISHING
            and item.review_id == review_id
            and self.grant(item)
        ):
            return await self.ui.post("Отправка уже началась.\n" + delivery.report(item))
        if (
            not item
            or not self.book.current(item)
            or item.owner != self.ui.owner
            or item.stage != REVIEW
            or not item.review_id
            or item.review_id != review_id
            or not self.has(item, "submit")
        ):
            raise Unavailable("Заявка уже закрыта или отправка началась.")
        # Идущая правка владельца держит старый объект. Он больше не пройдёт current().
        restored = deepcopy(item)
        restored.entities = []  # Старый снимок до появления выделений.
        for k, value in item.submitted.items():
            setattr(restored, k, value)
        restored.version += 1
        self.reset_review(restored)
        self.book.items[pid] = restored
        self.book.save(restored)
        if task := self.book.generations.get(pid):
            task.cancel()
        await self.inform(restored, "Автор отозвал заявку.", owner=True)
        if restored.selection:
            return await self.reopen_selection(restored)
        await self.view(restored)

    @staticmethod
    def reset_review(item):
        if item.selection:
            item.selection.reopen()
        item.stage, item.review_id, item.submitted = "draft", "", {}
        item.reviewer_mid = 0
        if not item.everyone:
            item.via_review = False

    async def review_card(self, item, *, proposed=None):
        current = item
        item = proposed or current
        if not self.chief:
            return await self.status_card(item)
        grant = self.grant(item)
        if not grant or not self.has(item, "submit"):
            raise Unavailable("Автор потерял доступ.")
        rows = await compose.snapshot(self.runtime, item)
        if not self.book.current(current) or item.stage != REVIEW:
            raise Unavailable("Заявка отозвана.")
        header = [
            f"📩 На согласовании · {delivery.identity(item)}",
            f"✍️ {grant.name} · ID {grant.uid}",
        ]
        header.append(lisa_mode.preview(item.wartime, item.active_mode()))
        if details := war_voice.preview(item.war):
            header.append(details)
        for target in item.recipients:
            room = self.runtime.rooms.get(target["chat"])
            role = grant.role_at(target["chat"])
            ok = delivery.permitted(self.runtime, item, target) and eligible(
                self.runtime.store, room, target
            )
            header.append(f"💬 {destination(target)} · " + (ROLES[role] if ok else "пропуск"))
        if item.parent:
            header.append(f"💬 Выбранная реплика\n«{compose.selected(item, rows)['text']}»")
        actions = []
        if publishable(item.text):
            actions.append(self.button(item, "✅ Согласовать и отправить", "send"))
        else:
            header.append("⚠️ Нужно сократить до 300 знаков.")
        if item.edit:
            header.append("Правка не применена. Показана предыдущая версия.")
        actions.extend(
            [
                self.button(item, "✏️ Исправить вручную", "ask_replace"),
                self.button(item, "💬 Дать Лизе правки", "ask_edit"),
                self.button(item, "↩️ Вернуть с замечаниями", "ask_return"),
                self.button(item, "❌ Отклонить", "reject"),
            ]
        )
        header.append("🍎 Ответ Лизы")
        mid = await self.ui.post("\n".join(header), formatted=True)
        return await self.post_preview(current, item, mid, actions)

    async def decide(self, item, action, arg):
        if action == "reject":
            self.book.discard(item)
            await self.inform(item, "❌ Владелец отклонил публикацию.")
            return await self.ui.post("Заявка отклонена.")
        self.reset_review(item)
        item.comment, item.edit = arg, ""
        self.book.save(item)
        await self.inform(item, f"↩️ Вернули на доработку\n{arg}\nОткрой /admin → Требуют решения.")
        await self.ui.post("Заявка возвращена автору.")
