"""Отправка только утверждённой версии. Прогресс одной группы независим от остальных."""
from __future__ import annotations

import logging
from datetime import datetime

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .. import config
from ..groups import channel_history
from ..groups.delivery import tracked_part
from ..groups.state import MOSCOW
from ..services.session_messages import split_for_telegram
from . import compose
from .access import profile
from .publications import PUBLISHING, destination, eligible, publishable, target_room

log = logging.getLogger(__name__)

LABELS = {"waiting": "ожидает отправки", "done": "доставлено", "skipped": "пропущено",
          "failed": "не отправлено", "unknown": "доставка не подтверждена",
          "partial": "частично доставлено до обновления", "unchecked": "пропущено, доставка не подтверждена"}


def position(target):
    return len(target["ids"]) + len(target["manual"])


def format_rejected(exc):
    # Ошибки доступа, Reply и временные сбои остаются локальными для беседы.
    return isinstance(exc, TelegramBadRequest) and any(part in exc.message.casefold() for part in (
        "entity", "entities", "can't parse", "custom emoji", "custom_emoji",
        "wrong http url", "wrong url", "unsupported url", "url_invalid", "invalid url", "url is invalid",
    ))


def needs_correction(item):
    return any(t.get("format_error") for t in item.recipients)


def identity(item):
    name = "Готовый ответ" if item.source else compose.COMMANDS[item.mode].title if item.mode else "Черновик"
    if item.selection and item.selection.custom:
        name = "Свой текст"
    elif item.selection and not item.selection.selected:
        name = "Подборка"
    stamp = datetime.fromtimestamp(item.created, MOSCOW).strftime("%d.%m %H:%M")
    return f"№{item.id[:6]} · {stamp} · {name}"


def report(item):
    lines = ["Результат публикации · " + identity(item)]
    if needs_correction(item):
        lines.append("Telegram отклонил оформление. Рассылка остановлена. "
                     "Проверь ссылки и выделения и исправь текст вручную.")
        if any(t["status"] == "unknown" for t in item.recipients):
            lines.append("Сначала проверь беседы, где доставка не подтверждена.")
    for target in item.recipients:
        reason = target.get("reason")
        detail = f" · {reason}" if reason else ""
        if position(target) and target["status"] != "done":
            detail += f" · подтверждено частей {position(target)}"
        lines.append(f"{destination(target)} — {LABELS[target['status']]}{detail}")
    return "\n".join(lines)


def _record(runtime, item, target, room):
    if target.get("channel"):
        channel_history.delivered(runtime.store, room, item, target)
        target["status"] = "done"
        return
    store = runtime.store
    # Если процесс прервался после fsync события, не дописываем его второй раз.
    if not any(r.get("publication") == item.id for r in store.events(room, after=target["attempt_seq"])):
        store.append(room, uid=0, at=target["at"], text=item.text, ids=target["ids"],
                     kind="publication", mask=item.mask, entities=item.entities, parent=item.parent, thread=item.thread,
                     missing=target["manual"], boundary=target["attempt_seq"], publication=item.id,
                     mode="ready" if item.source or (item.selection and item.selection.custom) else item.mode,
                     manual_mask=item.manual_mask, wartime=item.wartime,
                     own=item.owner == config.OWNER_TELEGRAM_ID or item.via_review)
        if room.last_mid == target["attempt_mid"] and target["at"] >= room.last_at:
            runtime.interrupt(room, automatic_only=True)
            room.appearance(target["at"])
    store.save(room)
    target["status"] = "done"


def permitted(runtime, item, target):
    if bool(target.get("channel")) != item.is_channel:
        return False
    if item.is_channel and (item.identity or item.via_review or item.parent or item.thread):
        return False
    if target.get("revoked"):
        return False
    if not item.identity:
        return item.owner == config.OWNER_TELEGRAM_ID
    grant = profile(runtime.bot, item.owner)
    return bool(grant and grant.permits_target(item, item.permission, target))


def can_retry(runtime, item, target):
    room = target_room(runtime, target)
    return (permitted(runtime, item, target) and publishable(item.text) and not position(target) and eligible(runtime.store, room, target)
            and room.title == target["title"])


def _complete(runtime, item, target):
    room = target_room(runtime, target)
    # Для старой многочастной отправки сохраняем известный прогресс без досылки.
    if position(target) < len(split_for_telegram(item.text)):
        target["status"] = "partial"
    elif room and room.invite == target["invite"] and room.stage == "active":
        _record(runtime, item, target, room)
    else:
        target.update(status="done", reason="подтверждено для предыдущего приглашения")


def reconcile(runtime, book, item):
    for target in item.recipients:
        if target["status"] not in {"waiting", "failed"}:
            continue
        if position(target):
            _complete(runtime, item, target)
        elif not permitted(runtime, item, target):
            target.update(status="skipped", reason="права автора отозваны")
        elif not publishable(item.text):
            target.update(status="skipped", reason="текст не соответствует ограничению длины")
        elif not eligible(runtime.store, target_room(runtime, target), target):
            target.update(status="skipped", reason="пауза или смена приглашения")
        else:
            continue
        book.save(item)


def recover(runtime, book):
    # Подтверждённый ID уже обозначает доставку. До первого выбора реплики
    # достраиваем журнал и границу, не обращаясь к Telegram.
    for item in list(book.items.values()):
        if item.stage == PUBLISHING:
            try:
                reconcile(runtime, book, item)
            except (OSError, ValueError) as exc:
                log.warning("Не удалось завершить запись публикации (%s)", type(exc).__name__)


def _failure(target, status, reason):
    # Отказ в повторе ничего не говорит о результате предыдущей попытки.
    if target["status"] != "unknown":
        target["status"] = status
    target["reason"] = reason


async def _one(runtime, book, item, target, action):
    chat = target["chat"]
    async with runtime.locks[chat]:
        if not book.current(item):
            return
        room = target_room(runtime, target)
        target.pop("reason", None)
        if action == "seen":
            target["at"] = target["attempt_at"]
            target["manual"].append([position(target), target["at"], runtime.now()])
            target["status"] = "waiting"
            book.save(item)
        if position(target):
            _complete(runtime, item, target)
            return
        if not permitted(runtime, item, target):
            _failure(target, "skipped", "права автора отозваны")
            return
        if not room or room.invite != target["invite"] or room.stage != "active":
            _failure(target, "skipped", "приглашение больше не действует")
            return
        if not eligible(runtime.store, room, target):
            _failure(target, "skipped", "беседа была на паузе или разрешение отозвано")
            return
        if not publishable(item.text):
            _failure(target, "skipped", "текст не соответствует ограничению длины")
            return
        try:
            if not await runtime.check(room, writing=True):
                if room.stage == "left":
                    _failure(target, "skipped", "Лиза вышла из беседы")
                elif item.is_channel:
                    _failure(target, "failed", "проверь право «Публикация сообщений» в канале")
                else:
                    _failure(target, "failed", "нет права писать в беседу")
                return
            if room.title != target["title"]:
                _failure(target, "skipped", "название изменилось, нужен новый предпросмотр")
                return
            await compose.snapshot(runtime, item)
        except compose.Unavailable as exc:
            _failure(target, "skipped", str(exc))
            return
        except Exception:
            _failure(target, "failed", "не удалось проверить участие")
            return
        if not book.current(item):
            return

        if not permitted(runtime, item, target):
            _failure(target, "skipped", "права автора отозваны")
            return
        if runtime.paused():
            return

        def persist():
            if position(target):
                target["status"] = "waiting"
            book.save(item)

        def refused(exc):
            if format_rejected(exc):
                target["format_error"] = True
                _failure(target, "failed", "Telegram отклонил оформление")
                return
            reason = ("ограничение Telegram" if isinstance(exc, TelegramRetryAfter)
                      else "Telegram отклонил отправку, проверь права и исходное сообщение")
            _failure(target, "failed", reason)

        try:
            await tracked_part(runtime.bot, room, target, item.text, runtime.now(), persist, on_refusal=refused,
                               parent=item.parent, thread=item.thread, poem=item.poem, entities=item.entities)
        except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
            return
        except BaseException as exc:
            if not target.get("sending"):
                raise
            target.update(status="unknown", sending=False)
            book.save(item)
            if not isinstance(exc, Exception):
                raise
            return
        _record(runtime, item, target, room)


async def deliver(runtime, book, item, action="send", index=None):
    if item.stage != PUBLISHING or runtime.replaying:
        raise compose.Unavailable("Публикация недоступна.")
    if needs_correction(item) and action not in {"seen", "skip"}:
        raise compose.Unavailable("Сначала исправь оформление и подтверди новый предпросмотр.")
    for i, target in enumerate(item.recipients):
        if runtime.paused() and action not in {"seen", "skip"}:
            break
        if index is not None and i != index:
            continue
        if action in {"seen", "again", "skip"}:
            if index is None or target["status"] != "unknown":
                continue
            if action == "skip":
                target["status"] = "unchecked"
                book.save(item)
                continue
        elif target["status"] != ("failed" if action == "retry" else "waiting"):
            continue
        await _one(runtime, book, item, target, action)
        book.save(item)
        if target.get("format_error"):
            break
