"""HTTP-интерфейс локального Docker-стенда."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from contextlib import suppress
from contextvars import copy_context
from pathlib import Path

from aiogram import Dispatcher
from aiohttp import web
from pydantic import ValidationError

from .. import apple_telegram, handlers, llm, request_runtime, userctx
from ..commands import LISA_COMMANDS, STUDIO_COMMANDS
from ..config import DOMAINS, LLM_API_KEY, LLM_PROVIDER_NAME
from ..services import apples
from ..services.session_messages import DOMAIN_LABELS
from . import books
from .chat import DIARY_COMMAND, RETENTION_MS, Chat, now_ms
from .devices import Devices
from .history import History, _clear_runtime
from .lab import Job, fork, scenario
from .provider import probe
from .scenarios import CASES
from .settings import MODELS, Drafts, compare
from .simulation import Simulation

STATIC = Path(__file__).with_name("static")
# Старые сообщения в истории ссылаются на исходное фото и стикер.
MIRROR_IMAGES = {
    "start-mirror.jpg": "image/jpeg",
    "start-mirror.png": "image/png",
    "start-mirror.webp": "image/webp",
}


class Studio:
    def __init__(self, key, drafts, wifi="", history=None):
        self.devices = Devices(drafts.db, key, wifi)
        self.drafts = drafts
        self.chats = {}
        self.phone_chats = {}
        self.jobs = {}
        self.history = history
        self.single = isinstance(drafts.edition, apples.AppleEdition)
        if self.history:
            if self.single:
                drafts.import_trials(history)
            for chat in self.history.load(drafts):
                self.register(chat)
        router = apple_telegram.router if self.single else handlers.router
        self.dispatcher = router.parent_router
        if self.dispatcher is None:
            self.dispatcher = Dispatcher()
            self.dispatcher.include_router(router)

    def register(self, chat):
        chat.history = self.history
        chat.on_clear = self.forget
        self.chats[str(chat.uid)] = chat

    def new_chat(self, mode="owner"):
        if mode not in (("owner", "public", "group") if self.single else ("owner",)):
            raise ValueError("Неизвестный режим чата.")
        uid = secrets.randbits(48) + 1
        while str(uid) in self.chats or userctx.root_for(uid).exists():
            uid = secrets.randbits(48) + 1
        chat = Chat(uid, mode)
        if mode == "group":
            chat.title = "Группа с Лизой"
        if not self.drafts.edition.reaction.auto_mask:
            chat.reaction_mask = self.drafts.edition.manual_mask()
        return chat

    def available_chat(self, cid):
        chat = self.chats.get(cid)
        return chat if chat and chat.last_at + RETENTION_MS > now_ms() else None

    def chat(self, request):
        chat = self.available_chat(request.match_info["cid"])
        if chat is None:
            raise web.HTTPNotFound(text="Чат удалён или срок хранения истёк.")
        return chat

    @web.middleware
    async def local_access(self, request, handler):
        self.devices.check_origin(request)
        if request.method not in {"HEAD", "GET"} and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        if request.path.startswith("/api/") and request.path != "/api/login":
            if not self.devices.authorized(request):
                raise web.HTTPUnauthorized(text="В этом браузере нужно войти на стенд.")
        if request["mobile"]:
            # Разрешаем только конкретные обработчики. Новый маршрут студии
            # по умолчанию остаётся доступен исключительно с компьютера.
            if request.path.startswith("/api/"):
                if handler not in (self.login, self.logout, self.catalog, self.phone_chat):
                    raise web.HTTPForbidden(text="Эта функция доступна только с компьютера.")
            elif request.path not in {"/", "/phone.js", "/app.css", "/studio.css", "/lisa-gothic.woff"}:
                raise web.HTTPForbidden()
        try:
            response = await handler(request)
        except sqlite3.Error:
            logging.exception("Ошибка хранилища студии")
            raise web.HTTPServiceUnavailable(text="Хранилище студии недоступно. Проверь место на диске.") from None
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            detail = str(error.get("ctx", {}).get("error", "Проверьте формат данных и обязательные поля."))
            raise web.HTTPBadRequest(text=detail) from None
        except (KeyError, AttributeError, IndexError):
            raise web.HTTPBadRequest(text="Проверьте параметры запроса.") from None
        except (ValueError, TypeError) as exc:
            if isinstance(exc, json.JSONDecodeError):
                raise web.HTTPBadRequest(text="Ожидался JSON.") from None
            raise web.HTTPBadRequest(text=str(exc)) from None
        return response

    async def login(self, request):
        return self.devices.login(request, await body(request))

    async def logout(self, request):
        response = self.devices.logout(request)
        if request["mobile"]:
            await self.clean_phones()
        return response

    async def pair(self, request):
        if request["mobile"]:
            raise web.HTTPForbidden(text="Подключать устройства можно только с компьютера.")
        if request.method == "DELETE":
            self.devices.phone.clear()
            self.devices.invitation = None
            await self.clean_phones()
            return web.json_response({"ok": True})
        return web.json_response(self.devices.invite())

    async def provider(self, request):
        return web.json_response(await probe(llm._client))

    async def catalog(self, request):
        if request["mobile"]:
            return web.json_response({"mobile": True, "chats": []})
        return web.json_response({
            "wifi": bool(self.devices.wifi), "mobile": request["mobile"],
            "chats": self.list_chats(),
            "masks": {k: m.name for k, m in self.drafts.edition.available().items()},
            "provider": LLM_PROVIDER_NAME, "models": MODELS, "llm_ready": bool(LLM_API_KEY),
            "commands": ({item.command: item.description for item in LISA_COMMANDS} if self.single else
                         {item.command: item.description for item in STUDIO_COMMANDS} | {"dnevnik": DIARY_COMMAND}),
        })

    async def phone_chat(self, request):
        if not request["mobile"] or not self.single:
            raise web.HTTPForbidden(text="Чат доступен только на подключённом телефоне в студии Лизы.")
        text = None
        if request.method == "POST":
            data = await body(request)
            text = data.get("text")
            if set(data) != {"text"} or not isinstance(text, str) or not 1 <= len(text.strip()) <= 10000:
                raise web.HTTPBadRequest(text="Пришли текст до 10 000 знаков.")
            text = text.strip()
            if text.startswith("/") and text not in {"/start", "/pebble"}:
                raise web.HTTPForbidden(text="Доступны /start и /pebble.")
        if not self.devices.authorized(request):
            raise web.HTTPUnauthorized()
        key = request["phone_id"]
        chat = self.phone_chats.get(key)
        if text:
            if not chat:
                chat = self.new_chat("public")
                chat.phone = True
                self.phone_chats[key] = chat
            if chat.tasks:
                raise web.HTTPConflict(text="Дождись ответа Лизы.")
            with userctx.user_scope(chat.uid):
                chat.submit(self.dispatcher, self.drafts, text, chat.model, None)
            # Прошлые ходы нужны телефону только для отображения. Источник
            # контекста Лизы — отдельный временный raw, как у обычного чата.
            del chat.turns[:-50]
        turns = []
        if chat:
            for turn in chat.turns:
                answers = [m["text"] for m in turn["messages"]]
                if turn["status"] == "ошибка":
                    answers = ["Не удалось получить ответ. Попробуй позже."]
                turns.append({"input": turn["input"], "answers": answers})
        view = {"busy": bool(chat and chat.tasks), "turns": turns}
        if chat and chat.waiting:
            view["waiting"] = chat.waiting["text"]
        return web.json_response(view)

    async def clean_phones(self):
        self.devices.expire_phones()
        expired = [self.phone_chats.pop(key) for key in self.phone_chats.keys() - self.devices.phone.keys()]
        for chat in expired:
            for task in chat.tasks:
                task.cancel()
            await asyncio.gather(*chat.tasks, return_exceptions=True)
            await chat.bot.session.close()
            copy_context().run(_clear_runtime, chat.uid)

    def list_chats(self, query=""):
        cutoff = now_ms() - RETENTION_MS
        query = query.strip().casefold()
        result = []
        for chat in reversed(self.chats.values()):
            if chat.cleared or chat.last_at <= cutoff:
                continue
            if query and query not in chat.title.casefold() and not any(
                query in turn["input"].casefold() or any(query in msg["text"].casefold()
                                                       for msg in turn["messages"])
                for turn in chat.turns
            ):
                continue
            result.append(chat.info())
        return sorted(result, key=lambda c: c["lastAt"], reverse=True)

    async def chat_list(self, request):
        return web.json_response(self.list_chats(request.query.get("q", "")))

    async def manage_chat(self, request):
        data = await body(request)
        chat = self.chat(request)
        if request.method == "DELETE":
            if chat.tasks:
                raise web.HTTPConflict(text="Дождись окончания ответа перед удалением чата.")
            await self.remove(chat)
            return web.json_response({"ok": True})
        title = data.get("title")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
            raise ValueError("Введи название длиной от 1 до 120 символов.")
        chat.title, chat.renamed = title.strip(), True
        chat.save()
        chat.emit("info", chat.info())
        return web.json_response(chat.info())

    async def remove(self, chat):
        cid = str(chat.uid)
        if chat.simulation:
            await chat.simulation.shutdown()
            await chat.simulation.bot.session.close()
        self.history.erase(chat.uid)
        self.chats.pop(cid)
        self.forget(cid)
        chat.emit("deleted", {"id": cid})
        chat.replays.clear()
        chat.turns.clear()
        await chat.bot.session.close()

    async def expire(self):
        await self.clean_phones()
        cutoff = now_ms() - RETENTION_MS
        if self.single:
            self.drafts.import_trials(self.history)
        for chat in list(self.chats.values()):
            if chat.last_at <= cutoff and not chat.tasks:
                await self.remove(chat)

    async def retention(self, app):
        async def hourly():
            while True:
                await asyncio.sleep(3600)
                try:
                    await self.expire()
                except Exception:
                    logging.exception("Не удалось очистить истёкшие веб-чаты")
        task = asyncio.create_task(hourly())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def forget(self, cid):
        for key, job in list(self.jobs.items()):
            if job.source and job.source["chat"] == cid:
                self.jobs.pop(key)
                if not job.task.done():
                    job.cancel()

    async def create_chat(self, request):
        data = await body(request) if request.can_read_body else {}
        chat = self.new_chat(data.get("mode", "owner"))
        if chat.mode == "group":
            chat.simulation = Simulation(chat, self.drafts, self.history.folder)
            await chat.simulation.act({"action": "invite", "version": chat.next_id})
        self.register(chat)
        chat.save()
        return web.json_response(chat.info(), status=201)

    async def group(self, request):
        data = await body(request) if request.method == "POST" else None
        chat = self.chat(request)
        if chat.mode != "group":
            raise web.HTTPNotFound(text="Это личный чат.")
        if not chat.simulation:
            chat.simulation = Simulation(chat, self.drafts, self.history.folder)
        if data is not None:
            task = asyncio.current_task()
            chat.tasks.add(task)
            try:
                await chat.simulation.act(data)
            finally:
                chat.tasks.discard(task)
        viewer = str(data.get("uid")) if data is not None else request.query.get("viewer", "")
        return web.json_response(chat.simulation.view(int(viewer) if viewer.isdecimal() and len(viewer) <= 10 else None))

    async def submit(self, request):
        data = await body(request)
        chat = self.chat(request)
        if chat.mode == "group":
            raise web.HTTPConflict(text="Выбери участника и отправь сообщение в группу.")
        if chat.mode == "public" and ("menu" in data or data.get("mask") is not None):
            raise web.HTTPForbidden(text="У пользователя нет кнопок владельца.")
        if self.single and "menu" in data:
            menu, value = data["menu"], data.get("value")
            if not isinstance(value, str) or type(menu) is not int or menu not in chat.menus or chat.tasks:
                raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
            source, message = next(((t, m) for t in reversed(chat.turns)
                                    for m in t["messages"] if m["id"] == menu), (None, None))
            if message is None:
                raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
            # Идентификатор сообщения и набор разрешённых кнопок проверяются вместе.
            if not any(b["value"] == value for b in message.get("buttons", ())):
                raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
            if value.startswith("ctx:") and value != "ctx:redo" and not value.startswith("ctx:write:"):
                if not await chat.edit_context(self.dispatcher, self.drafts, source, message, value):
                    raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
                return web.json_response({"turn": source["id"], "chat": chat.info(), "edited": True}, status=202)
            if (value not in self.drafts.edition.variants and value != "ctx:redo"
                    and not value.startswith("ctx:write:")):
                raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
            turn = chat.submit(self.dispatcher, self.drafts, source["input"], source["model"], apples.MASK, (menu, value))
            return web.json_response({"turn": turn["id"], "chat": chat.info()}, status=202)
        if "retry" in data:
            number = data["retry"]
            if type(number) is not int or not chat.retry(self.dispatcher, number):
                raise web.HTTPConflict(text="Повтор доступен только для последнего неудачного запроса.")
            return web.json_response({"turn": number, "chat": chat.info()}, status=202)
        model = data.get("model", chat.model)
        mask = data.get("mask")
        if model not in MODELS or mask is not None and mask not in self.drafts.edition.available():
            raise ValueError("Выберите модель и маску из списка.")
        button = None
        if "menu" in data:
            value, menu = data.get("value"), data["menu"]
            variants = {
                f"ask:{d}": DOMAIN_LABELS.get(d, "Пусть бот выберет сам") for d in (*DOMAINS, "any")}
            if type(menu) is not int or value not in variants:
                raise ValueError("Неизвестная кнопка.")
            if menu not in chat.menus:
                raise web.HTTPConflict(text="Эта кнопка уже недоступна.")
            button = (menu, value)
            text = variants[value]
        else:
            text = data.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Введите текст сообщения.")
            text = text.strip()
            if not self.single and text.split(maxsplit=1)[0].lower() == "/dnevnik":
                if text.lower() != "/dnevnik":
                    raise ValueError("Отправь /dnevnik отдельным сообщением без добавлений.")
                status = await books.diary(chat, self.drafts, model)
                return web.json_response({"diary": status, "chat": chat.info()})
        turn = chat.submit(self.dispatcher, self.drafts, text, model, mask, button)
        return web.json_response({"turn": turn["id"], "chat": chat.info()}, status=202)

    async def diary(self, request):
        chat = self.chat(request)
        if request.method == "PUT":
            enabled = (await body(request)).get("enabled")
            if type(enabled) is not bool:
                raise ValueError("Выбери состояние дневника.")
            chat.diary_enabled = enabled
            chat.save()
            chat.emit("info", chat.info())
        return web.json_response({"enabled": chat.diary_enabled, "pages": self.history.pages(chat.uid)})

    async def page_trace(self, request):
        chat = self.chat(request)
        return web.json_response(self.history.page_trace(chat.uid, int(request.match_info["number"])))

    async def collection(self, request):
        chat = self.chat(request)
        if request.method == "POST":
            return web.json_response(await books.tour(chat, self.drafts))
        return web.json_response(books.collection(chat))

    async def select_model(self, request):
        model = (await body(request)).get("model")
        chat = self.chat(request)
        if not isinstance(model, str) or model not in MODELS:
            raise ValueError("Выберите модель из списка.")
        chat.model = model
        chat.save()
        chat.emit("info", chat.info())
        return web.json_response(chat.info())

    async def select_reaction_mask(self, request):
        chat = self.chat(request)
        if chat.mode != "owner":
            raise web.HTTPForbidden(text="Только владелец может менять настроение.")
        mask = (await body(request)).get("mask")
        edition = self.drafts.edition
        if edition.reaction.auto_mask or not isinstance(mask, str) or mask not in edition.available():
            raise ValueError("Выберите доступную маску при выключенном автовыборе.")
        chat.reaction_mask = mask
        chat.save()
        chat.emit("info", chat.info())
        return web.json_response(chat.info())

    async def events(self, request):
        chat = self.chat(request)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        await response.prepare(request)
        queue = asyncio.Queue(maxsize=128)
        chat.listeners.add(queue)
        try:
            snapshot = json.dumps({**chat.info(), "turns": chat.turns, "cleared": chat.cleared,
                                   "waiting": chat.waiting}, ensure_ascii=False)
            await response.write(f"event: snapshot\ndata: {snapshot}\n\n".encode())
            while self.devices.authorized(request):
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=10)
                except TimeoutError:
                    frame = b": keepalive\n\n"
                if frame is None:
                    break
                if not self.devices.authorized(request):
                    break
                await response.write(frame)
                if frame.startswith(b"event: deleted"):
                    break
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            chat.listeners.discard(queue)
        return response

    async def settings(self, request):
        if request.method == "PUT":
            data = await body(request)
            if data.get("revision") != self.drafts.revision:
                raise web.HTTPConflict(text="Черновик изменился в другой вкладке. Откройте редактор заново.")
            before = self.drafts.edition
            self.drafts.save(data)
            if self.single and before.variants != self.drafts.edition.variants:
                for chat in self.chats.values():
                    chat.refresh_variants(self.drafts.edition)
        return web.json_response(self.drafts.view())

    async def diff(self, request):
        return web.Response(text=self.drafts.diff(), content_type="text/plain", headers={
            "Content-Disposition": 'attachment; filename="yablonnaya-prompts.diff"',
        })

    async def versions(self, request):
        source = self.drafts.snapshot(int(request.match_info["number"])).edition.model_dump()
        other = request.query.get("other")
        target = self.drafts.snapshot(int(other)).edition.model_dump() if other else self.drafts.data
        return web.json_response({"edition": source, "diff": compare(source, target)})

    async def prompt_history(self, request):
        name = request.query.get("path", "")
        if name not in self.drafts.base:
            raise ValueError("Выберите промпт.")
        return web.json_response(self.drafts.prompt_history(name))

    async def sections(self, request):
        data = await body(request)
        edition = self.drafts.edition_type.model_validate(data["edition"])
        if not self.single and data["task"] == "lisa-diary":
            return web.json_response({"Личность Лизы": edition.prompts["core/lisa.md"],
                                      "Дневник Лизы": edition.lisa_diary.prompt()})
        if self.single:
            if data["task"] not in apples.MODES:
                raise ValueError("Выберите режим Лизы.")
            dialogue = data["task"] == "reaction"
            sources = data.get("sources", edition.defaults(data["task"]))
            if not isinstance(sources, list) or any(not isinstance(k, str) or k not in apples.SOURCES for k in sources):
                raise ValueError("Неизвестный источник контекста.")
            if data.get("chooser"):
                parts = edition.chooser(data["task"], dialogue=dialogue, sources=sources)
            else:
                parts = edition.sections(data["task"], data["mask"], sources=sources,
                                         disposition=data.get("disposition", "plain"), dialogue=dialogue)
            for key, value in edition.surroundings(sources).items():
                parts["Контекст · " + apples.BLOCKS[key]] = value
            return web.json_response(parts)
        return web.json_response(edition.sections(data["task"], data["mask"]))

    async def publication(self, request):
        if request.method == "GET":
            return web.json_response(self.drafts.preview())
        data = await body(request)
        try:
            self.drafts.publish(data.get("token"))
        except OSError:
            raise web.HTTPConflict(text="Не удалось записать файл. Проверьте каталог публикации.")
        return web.json_response(self.drafts.view())

    async def library(self, request):
        kind = request.match_info["kind"]
        if kind not in {"case", "report", "vote", "feedback"}:
            raise web.HTTPNotFound()
        if request.method == "POST":
            data = await body(request)
            if kind == "case":
                self.drafts.record(kind, scenario(data))
            elif kind == "report":
                row = next((r for r in self.drafts.records(kind) if r["id"] == data["id"]), None)
                if not row or type(data["rating"]) is not int or not 1 <= data["rating"] <= 5:
                    raise ValueError("Выберите оценку от 1 до 5.")
                row["rows"][int(data["index"])]["rating"] = data["rating"]
                self.drafts.record(kind, row, row["id"])
            elif kind == "feedback":
                if data.get("delete"):
                    with self.drafts.db:
                        self.drafts.db.execute("DELETE FROM records WHERE kind='feedback' AND id=?", (data["delete"],))
                else:
                    record = {k: str(data.get(k, "")) for k in
                              ("input", "answer", "corrected", "task", "model", "mask", "label", "revision")}
                    if not record["answer"].strip() or record["task"] not in {"ask", "reaction"}:
                        raise ValueError("Выберите ответ для оценки.")
                    self.drafts.record(kind, record)
            else:
                raise web.HTTPMethodNotAllowed("POST", ["GET"])
        records = self.drafts.records(kind)
        if kind == "case":
            records = [*CASES, *records]
            if self.single:
                records = [r for r in records if r["task"] == "reaction"]
        return web.json_response(records)

    async def start_job(self, request):
        if not LLM_API_KEY:
            raise web.HTTPConflict(text="Для запуска нужна модель. Настройте ключ в .env.")
        data = await body(request)
        if len(self.jobs) >= 50:
            oldest = next((key for key, job in self.jobs.items() if job.task.done()), None)
            if not oldest:
                raise web.HTTPTooManyRequests()
            self.jobs.pop(oldest)
        job = Job(self, data, report="cases" in data)
        self.jobs[job.id] = job
        return web.json_response(job.state, status=202)

    def job(self, request):
        job = self.jobs.get(request.match_info["job"])
        if not job or (job.source and not self.available_chat(job.source["chat"])):
            raise web.HTTPNotFound(text="Эксперимент завершён.")
        return job

    async def job_action(self, request):
        data = await body(request)
        job = self.job(request)
        action = data.get("action")
        if action == "stop":
            if not job.task.done():
                job.cancel()
        elif action == "retry":
            job.retry(data["index"])
        elif action == "vote":
            job.score(data["winner"])
        elif action == "fork" and type(job.vote) is int:
            chat = self.new_chat()
            source = self.available_chat(job.source["chat"]) if job.source else None
            await fork(job.variant_snapshot(job.vote), job.choices[job.vote], job.state["variants"][job.vote], chat, source)
            chat.turns[-1]["steps"] = job.shared + chat.turns[-1]["steps"]
            self.register(chat)
            chat.save(*chat.turns, checkpoint=True)
            return web.json_response(chat.info())
        else:
            raise ValueError("Недоступное действие.")
        return web.json_response(job.state)

    async def job_events(self, request):
        job = self.job(request)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        listener = asyncio.Event()
        job.listeners.add(listener)
        try:
            while self.devices.authorized(request):
                listener.clear()
                data = json.dumps(job.state, ensure_ascii=False)
                done = job.state["status"] != "выполняется"
                await response.write(f"data: {data}\n\n".encode())
                if done:
                    break
                try:
                    await asyncio.wait_for(listener.wait(), timeout=10)
                except TimeoutError:
                    pass
        except ConnectionError:
            pass
        finally:
            job.listeners.discard(listener)
        return response

    async def shutdown(self, app):
        self.devices.phone.clear()
        await self.clean_phones()
        for job in self.jobs.values():
            if not job.task.done():
                job.cancel()
        await asyncio.gather(*(j.task for j in self.jobs.values()), return_exceptions=True)
        for chat in self.chats.values():
            for queue in chat.listeners.copy():
                if not queue.full():
                    queue.put_nowait(None)
        await request_runtime.shutdown()
        for chat in self.chats.values():
            await asyncio.gather(*chat.tasks, return_exceptions=True)
            if chat.simulation:
                await chat.simulation.shutdown()
                await chat.simulation.bot.session.close()
            await chat.bot.session.close()
        self.drafts.db.close()
        if self.history:
            self.history.db.close()


async def body(request):
    data = await request.json()
    if not isinstance(data, dict):
        raise ValueError("Ожидался объект JSON.")
    return data


def create_app(key, draft_path, publication=None, *, wifi="", history_path=None, drafts=None):
    studio = Studio(key, drafts or Drafts(draft_path, publication), wifi,
                    History(history_path or draft_path.parent / "chats.sqlite3"))
    app = web.Application(middlewares=[studio.local_access], client_max_size=4_000_000)

    async def asset(request):
        name = request.path.lstrip("/") or ("phone.html" if request["mobile"] else "index.html")
        if mime := MIRROR_IMAGES.get(name):
            return web.FileResponse(STATIC.parents[1] / "assets" / name, headers={"Content-Type": mime})
        return web.FileResponse(STATIC / name)

    async def headers(request, response):
        cached = request.path.lstrip("/") in MIRROR_IMAGES
        response.headers.update({
            "Cache-Control": "private, max-age=86400" if cached else "no-store",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        })
    app.on_response_prepare.append(headers)
    for name in ("", "app.css", "app.js", "phone.js", "history.js", "editor.js", "studio.js", "library.js", "lab.js", "lisa-gothic.woff",
                 "controls.js", "guide.js", "articles.js", "help.js", "parameters.js", "studio.css", "guide.css",
                 "prompt-map.js", "prompt-map.css", "books.js", "books.css", "icons.svg", "simulation.js",
                 *MIRROR_IMAGES):
        app.router.add_get("/" + name, asset)
    if not studio.single:
        app.add_routes([
            web.get("/api/chats/{cid}/diary", studio.diary), web.put("/api/chats/{cid}/diary", studio.diary),
            web.get("/api/chats/{cid}/diary/{number}/trace", studio.page_trace),
            web.get("/api/chats/{cid}/collection", studio.collection),
            web.post("/api/chats/{cid}/collection/tour", studio.collection),
        ])
    app.add_routes([
        web.get("/api/phone", studio.phone_chat), web.post("/api/phone", studio.phone_chat),
        web.get("/api/provider", studio.provider),
        web.post("/api/pair", studio.pair), web.delete("/api/pair", studio.pair),
        web.post("/api/logout", studio.logout), web.post("/api/login", studio.login), web.get("/api/catalog", studio.catalog),
        web.get("/api/chats", studio.chat_list), web.post("/api/chats", studio.create_chat),
        web.get("/api/chats/{cid}/group", studio.group), web.post("/api/chats/{cid}/group", studio.group),
        web.patch("/api/chats/{cid}", studio.manage_chat), web.delete("/api/chats/{cid}", studio.manage_chat),
        web.put("/api/chats/{cid}/model", studio.select_model),
        web.put("/api/chats/{cid}/reaction-mask", studio.select_reaction_mask),
        web.post("/api/chats/{cid}/messages", studio.submit), web.get("/api/chats/{cid}/events", studio.events),
        web.get("/api/settings", studio.settings), web.put("/api/settings", studio.settings),
        web.get("/api/prompts.diff", studio.diff),
        web.get("/api/versions/{number}", studio.versions),
        web.get("/api/prompt-history", studio.prompt_history),
        web.post("/api/sections", studio.sections),
        web.get("/api/publication", studio.publication), web.post("/api/publication", studio.publication),
        web.get("/api/library/{kind}", studio.library), web.post("/api/library/{kind}", studio.library),
        web.post("/api/jobs", studio.start_job), web.post("/api/jobs/{job}", studio.job_action),
        web.get("/api/jobs/{job}/events", studio.job_events),
    ])
    app.on_shutdown.append(studio.shutdown)
    app.cleanup_ctx.append(studio.retention)
    return app
