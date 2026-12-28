"""Один актуальный ручной запрос на пользователя; отмена переживает рестарт."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from . import lisa_lines, model_context
from .repositories.request_state import RECENT_IDS as RECENT_IDS
from .repositories.request_state import (
    _seen,
    bot_state,
    interrupted_event,
    load_state,
    replace_latest,
    save_state,
)

log = logging.getLogger(__name__)
FAILURE_MESSAGE = lisa_lines.FAILED


@dataclass
class Request:
    bot: object
    uid: int
    bot_id: int
    id: str
    raw_event_id: str | None = None
    expired_menu_id: int | None = None
    prepared: dict = field(default_factory=dict)
    admitting: bool = False
    raw_session_id: str | None = None
    retry_event: dict | None = None
    prior_turns: list | None = None
    recorded: str | None = None
    superseded: bool = False
    failed: bool = False
    failure_message: str = FAILURE_MESSAGE
    task: asyncio.Task | None = None
    waiting: object | None = None


_current: ContextVar[Request | None] = ContextVar("manual_request", default=None)
_context_valid: ContextVar[Callable[[], bool] | None] = ContextVar("context_valid", default=None)
_deferred: ContextVar[asyncio.Event | None] = ContextVar("deferred_requests", default=None)
_active: dict[tuple[int, int], Request] = {}
_locks = WeakValueDictionary()
_background: set[asyncio.Task] = set()


def admission_lock(bot_id, uid):
    """Закрывает приём нового сообщения только на время окончательной доставки."""
    return _locks.setdefault((bot_id, uid), asyncio.Lock())


def returning(bot_id, uid):
    request = _active.get((bot_id, uid))
    return request if request and request.id.startswith("return:") else None


def current() -> Request | None:
    return _current.get()


class ContextExpired(Exception):
    """Данные больше нельзя использовать для генерации."""


@contextmanager
def require_context(valid: Callable[[], bool]):
    # Одна проверка действует и для вложенных шагов, повторов и запасных моделей.
    token = _context_valid.set(valid)
    try:
        yield
    finally:
        _context_valid.reset(token)


def check() -> None:
    request = current()
    if request is not None and request.superseded:
        raise asyncio.CancelledError
    valid = _context_valid.get()
    if valid is not None and not valid():
        raise ContextExpired


async def edit_controls(bot_id, uid, request_id, edit):
    """Меню не вытесняет последний запрос, в том числе неудачный."""
    key = (bot_id, uid)
    async with _locks.setdefault(key, asyncio.Lock()):
        state = load_state()
        record = bot_state(state, bot_id)
        if key in _active or _seen(record, bot_id, request_id) or not await edit(record):
            return False
        # За время редактирования клавиатуры другой бот мог обновить свой раздел.
        state = load_state()
        # За время правки меню независимый /waiting мог начать или закончить показ.
        record["waiting"] = bot_state(state, bot_id).get("waiting")
        record["seen"].append(request_id)
        state["bots"][str(bot_id)] = record
        save_state(state)
        return True


def mark_raw(event: dict) -> None:
    check()
    request = current()
    if request is None:
        return
    request.raw_event_id = event["event_id"]
    request.raw_session_id = event["session_id"]
    if request.admitting:
        # Одна замена _request.json связывает исходное событие с seen после prepare.
        return
    state = load_state()
    record = bot_state(state, request.bot_id)
    if record["latest"].get("id") == request.id:
        record["latest"].update(raw_event_id=request.raw_event_id, session_id=event["session_id"])
        save_state(state)


async def start_waiting(mode: str = "common") -> None:
    check()
    request = current()
    if request is not None and request.waiting is None:
        from .services.waiting_messages import WaitingMessage
        request.waiting = WaitingMessage(request, mode)
        await request.waiting.start()
    check()


async def finish_waiting() -> None:
    request = current()
    if request is not None and request.waiting is not None:
        await request.waiting.stop()
        request.waiting = None
    check()


def can_recover(bot_id: int, event_id: str | None) -> bool:
    record = bot_state(load_state(), bot_id)["latest"]
    if record.get("delivery") or record.get("id", "").startswith("return:"):
        return False
    return not record or (
        record.get("raw_event_id") == event_id
        and record.get("status") in {"running", "interrupted", "failed"}
    )


async def _execute(request: Request, work: Callable[[], Awaitable], gate: asyncio.Event | None) -> None:
    from . import session

    token = _current.set(request)
    status = "interrupted"
    try:
        if gate is not None:
            await gate.wait()
        if request.expired_menu_id:
            from .services.telegram_voices import remove_buttons

            await remove_buttons(request.bot, request.uid, request.expired_menu_id)
        check()
        await work()
        check()
        active_session = session.get()
        status = "failed" if request.failed or (
            request.raw_event_id and active_session
            and active_session.pending_answer_event_id == request.raw_event_id
        ) else "completed"
    except asyncio.CancelledError:
        active = model_context.experiment.get()
        if active:
            active.interrupt()
        raise
    except Exception:
        status = "failed"
        log.exception("manual request failed uid=%s", request.uid)
        # Сбой закрытия очереди после записи полного ответа требует сверки
        # на диске. Сообщать человеку, что ответа нет, уже нельзя.
        if not request.superseded and request.recorded != request.id:
            with suppress(Exception):
                await finish_waiting()
                check()
                await request.bot.send_message(request.uid, request.failure_message)
    finally:
        try:
            if request.waiting is not None:
                await request.waiting.stop()
            # Старый finally не должен перезаписать состояние следующего запроса.
            state = load_state()
            record = bot_state(state, request.bot_id)
            latest = record["latest"]
            if not latest and not request.superseded:
                # /leta удаляет runtime вместе с данными; сохраняем ID самой команды,
                # чтобы повтор Telegram update не удалил уже новые записи.
                latest.update(id=request.id, status=status, raw_event_id=None)
                record["seen"].append(request.id)
                record["ask_menu_id"] = None
            if latest.get("id") == request.id and not request.superseded:
                latest["status"] = status
                if request.recorded == request.id and latest.get("delivery"):
                    latest["delivery"]["recorded"] = True
                save_state(state)
        except Exception:
            log.exception("request cleanup failed uid=%s", request.uid)
        finally:
            key = (request.bot_id, request.uid)
            if _active.get(key) is request:
                _active.pop(key, None)
            _current.reset(token)


async def run(
    bot, uid: int, request_id: str, work: Callable[[], Awaitable],
    *, prepare: Callable[[], Awaitable[dict]] | None = None, resume: bool = False,
    guard: Callable[[], bool] | None = None,
    claim: Callable[[dict], bool] | None = None,
    delayed: bool = False, input_session: str | None = None,
) -> bool:
    """Приём сериализован отдельно от генерации; каждый принятый текст успевает в raw."""
    from . import session

    key = (bot.id, uid)
    if not request_id.startswith("return:") and (prior := returning(bot.id, uid)):
        if prior.task and prior.task is not asyncio.current_task():
            if deferring() and not delayed and prepare is None and not resume:
                # Кнопки предыдущего экрана уже устарели. Живая команда ждёт
                # только свою серию, не занимая общий обработчик обновлений.
                if guard or claim or not request_id.startswith("message:"):
                    return False
                state = load_state()
                record = bot_state(state, bot.id)
                if _seen(record, bot.id, request_id) or request_id in record.get("delayed_commands", []):
                    return False
                record.setdefault("delayed_commands", []).append(request_id)
                save_state(state)

                async def later():
                    await asyncio.shield(prior.task)
                    await run(bot, uid, request_id, work, delayed=True)

                await after_admission(later)
                return True
            await asyncio.shield(prior.task)
    async with admission_lock(bot.id, uid):
        state = load_state()
        record = bot_state(state, bot.id)
        if not resume and _seen(record, bot.id, request_id):
            return False
        if delayed:
            if request_id not in record.get("delayed_commands", []):
                return False
            record["delayed_commands"].remove(request_id)
            if not record["delayed_commands"]:
                record.pop("delayed_commands")
        from .services.private_delivery import reconcile
        reconcile(bot.id, record["latest"])
        interrupted = not resume and prepare and record["latest"].get("id") == request_id
        retry_event = interrupted_event(request_id) if interrupted else None
        previous = _active.get(key)
        # Проверка и захват права на вариант атомарны относительно приёма нового текста.
        if guard is not None and (previous is not None or not guard()):
            return False
        if claim is not None and (previous is not None or not claim(record)):
            return False
        expired_menu = record["latest"].get("context_menu")
        if resume:
            if previous is not None and previous.task is not None and not previous.task.done():
                return False
        else:
            # Устойчивая замена записывается до отмены: kill здесь не воскресит старый raw.
            if prepare is None:
                record["seen"].append(request_id)
            replace_latest(record, {"id": request_id, "status": "admitting" if prepare else "running",
                                    "raw_event_id": None})
            if input_session:
                record["latest"]["session_id"] = retry_event["session_id"] if retry_event else input_session
            record.pop("context_editor", None)
            save_state(state)
            if previous is not None:
                previous.superseded = True
                if previous.task is not None and not previous.task.done():
                    previous.task.cancel()
                    with suppress(asyncio.CancelledError):
                        await previous.task
            active_session = session.get()
            if active_session is not None:
                active_session.pending_answer = None
                active_session.pending_answer_event_id = None
                active_session.pending_voice = None
                active_session.queued_answer = None
                session.persist_required()
        request = Request(bot, uid, bot.id, request_id, expired_menu_id=expired_menu, retry_event=retry_event)
        if resume:
            request.raw_event_id = record["latest"].get("raw_event_id")
        _active[key] = request
        token = _current.set(request)
        try:
            if prepare is not None:
                request.admitting = not resume
                request.prepared = await prepare()
                request.admitting = False
                if not resume:
                    state = load_state()
                    record = bot_state(state, bot.id)
                    record["latest"]["status"] = "running"
                    if request.raw_event_id:
                        record["latest"].update(raw_event_id=request.raw_event_id, session_id=request.raw_session_id)
                    record["seen"].append(request_id)
                    save_state(state)
            request.task = asyncio.create_task(_execute(request, work, _deferred.get()))
        except BaseException:
            if _active.get(key) is request:
                _active.pop(key, None)
            raise
        finally:
            _current.reset(token)
    if _deferred.get() is not None:
        return True
    try:
        await asyncio.shield(request.task)
    except asyncio.CancelledError:
        if not request.superseded:
            request.task.cancel()
            with suppress(asyncio.CancelledError):
                await request.task
            raise
    return True


@contextmanager
def defer():
    """Сначала принять весь офлайн-бэклог, затем запустить только актуальную работу."""
    gate = asyncio.Event()
    token = _deferred.set(gate)
    try:
        yield
    finally:
        _deferred.reset(token)
        gate.set()


def deferring():
    return _deferred.get() is not None


async def after_admission(work):
    """Служебная генерация после записи входа, вне очереди получения Telegram."""
    gate = _deferred.get()
    if gate is None:
        return await work()

    async def execute():
        await gate.wait()
        try:
            await work()
        except Exception:
            log.exception("service action failed")

    task = asyncio.create_task(execute())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def shutdown() -> None:
    jobs = list(_background)
    for task in jobs:
        task.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)
    requests = list(_active.values())
    for request in requests:
        if request.task is not None and not request.task.done():
            request.task.cancel()
    await asyncio.gather(*(r.task for r in requests if r.task is not None and not r.task.done()), return_exceptions=True)
    _active.clear()
    _locks.clear()
