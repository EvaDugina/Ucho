"""Один журнал на принятое /waiting. Новый вызов не затирает предыдущий."""

import json
from uuid import uuid4

from aiogram.exceptions import TelegramBadRequest, TelegramNotFound

from .. import lisa_mode, request_runtime, session_log, userctx
from ..atomic import atomic_write_json, sync_directory
from ..errors import LLMError
from ..services import dialogue_pause, waiting_messages
from ..telegram_extras import SendFolder
from .ledger import safe, track

# В одном процессе на путь приходится одна выполняемая попытка.
_running = set()


def valid(actor, item):
    return (
        actor.ui.valid()
        and not dialogue_pause.paused(actor.ui.bot.id, actor.ui.owner)
        and item["version"] == actor.ui.version
        and actor.can("waiting")
        and (actor.chief or not actor.service.book.epoch)
    )


def close(path):
    path.unlink(missing_ok=True)
    sync_directory(path.parent)


async def accept(actor, message):
    ui = actor.ui
    mid = message.message_id
    if ui.store.is_service(ui.owner, mid):
        return
    path = userctx.user_root() / ".ucho" / f"waiting-input-{ui.bot.id}-{mid}.json"
    if path.exists():
        return
    item = dict(bot=ui.bot.id, uid=ui.owner, version=ui.version, mid=mid, step="accepted")
    atomic_write_json(path, item)
    await run(actor, path, item, message.text, sender=message.from_user)


def pending_items(bot_id, uid):
    folder = userctx.root_for(uid) / ".ucho"
    items = []
    for path in sorted(folder.glob(f"waiting-input-{bot_id}-*.json")):
        if folder.is_symlink() or path.is_symlink():
            raise ValueError("unsafe command path")
        item = json.loads(path.read_text("utf-8"))
        if ((item["bot"], item["uid"]) != (bot_id, uid) or "version" not in item
                or item["step"] not in ("accepted", "started") or type(item["mid"]) is not int
                or path.name != f"waiting-input-{bot_id}-{item['mid']}.json"):
            raise ValueError("invalid command address")
        items.append((path, item))
    return items


async def review(actor):
    ui = actor.ui
    if dialogue_pause.paused(ui.bot.id, ui.owner):
        return
    for path, item in pending_items(ui.bot.id, ui.owner):
        if path in _running:
            continue
        if not valid(actor, item):
            close(path)
            continue
        sid = f"waiting-{ui.bot.id}-{item['mid']}"
        rows = session_log.iter_events(strict=True, sessions={sid})
        if any(r["role"] == "assistant" and r["session_id"] == sid for r in rows):
            close(path)
        elif item["step"] == "accepted" or item.get("sent_id"):
            await run(actor, path, item)
        else:
            await ui.post(
                "Остался запрос /waiting. Ответ мог уже прийти. Выполнить ещё раз?",
                ("Продолжить", choose, actor, path, item, True),
                ("Отмена", choose, actor, path, item, False),
                scope=("waiting", path),
            )


async def choose(actor, path, item, retry):
    if (path in _running or not path.is_file() or path.is_symlink() or not valid(actor, item)
            or json.loads(path.read_text("utf-8")) != item):
        return
    if retry:
        # Все экраны прежней попытки теряют силу до первого await.
        item = dict(item, step="accepted", attempt=uuid4().hex)
        atomic_write_json(path, item)
        await actor.ui.close(("waiting", path))
        await run(actor, path, item)
    else:
        close(path)
        await actor.ui.close(("waiting", path))
        await actor.ui.post("Выбор отменён.")


async def deliver(actor, path, item):
    ui = actor.ui
    ready = item["ready"]
    form = ready["form"]
    if form == "folder":
        finding = waiting_messages.Finding("files", ready["text"], form)
        try:
            sent = await ui.bot(SendFolder(chat_id=ui.owner, rich_message=finding.rich()))
        except (TelegramBadRequest, TelegramNotFound) as exc:
            if not waiting_messages.unsupported(exc) or not valid(actor, item):
                raise
            ready.update(form="terminal", text=finding.terminal_text())
            atomic_write_json(path, item)
        else:
            return sent.message_id
    if ready["form"] == "spoiler":
        finding = waiting_messages.Finding("files", ready["text"], "spoiler")
        text, marks = finding.render(ui.owner)
        return await ui.post(text, entities=[e.model_dump(exclude_none=True) for e in marks])
    return await ui.post(ready["text"], poem=True)


async def run(actor, path, item, text="/waiting", *, sender=None):
    ui = actor.ui
    sid = f"waiting-{ui.bot.id}-{item['mid']}"
    rows = session_log.iter_events(strict=True, sessions={sid})
    if not any(r["role"] == "user" and r["session_id"] == sid for r in rows):
        session_log.append_required(
            session_id=sid, role="user", kind="waiting", text=text, message_id=item["mid"]
        )
    ui.store.remember_service(ui.owner, item["mid"])

    async def generate():
        if not valid(actor, item):
            return
        item["step"] = "started"
        atomic_write_json(path, item)
        if "ready" not in item:
            try:
                async with waiting_messages.while_writing(ui.bot, ui.owner):
                    if not valid(actor, item):
                        return
                    with track(ui.bot, "/waiting", actor.chief), lisa_mode.generation() as wartime:
                        finding = await waiting_messages.generate_finding()
            except LLMError as exc:
                if not valid(actor, item):
                    return
                await ui.post(exc.lisa_reply)
                close(path)
                return
            if not valid(actor, item):
                return
            form = getattr(finding, "form", "terminal")
            answer = finding.terminal_text() if form == "terminal" else finding.text
            item["ready"] = dict(form=form, text=answer, wartime=wartime)
            atomic_write_json(path, item)
        mid = item.get("sent_id")
        if not mid:
            mid = await deliver(actor, path, item)
            if not mid:
                return
            item["sent_id"] = mid
            atomic_write_json(path, item)
        answer = item["ready"]["text"]
        if item["ready"]["form"] == "folder":
            ui.store.remember_service(ui.owner, mid)
        if actor.service:
            safe(
                actor.service.book.private,
                ui.owner,
                mid,
                "sent",
                command="/waiting",
                size=len(answer),
            )
            safe(actor.service.book.private, ui.owner, item["mid"], "command", command="/waiting",
                 sender=sender)
        session_log.append_required(
            session_id=sid, role="assistant", kind="waiting", text=answer, message_id=mid,
            metadata={"form": item["ready"]["form"], "wartime": item["ready"].get("wartime", False)}
        )
        close(path)

    async def guarded():
        if (path in _running or not path.is_file() or path.is_symlink()
                or json.loads(path.read_text("utf-8")) != item):
            return
        _running.add(path)
        try:
            await generate()
        finally:
            _running.discard(path)

    await request_runtime.after_admission(guarded)
