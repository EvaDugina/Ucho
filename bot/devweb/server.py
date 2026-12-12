"""HTTP-интерфейс локального Docker-стенда."""
from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path

from aiogram import Dispatcher
from aiohttp import web
from pydantic import ValidationError

from .. import handlers, llm, request_runtime
from ..commands import BOT_COMMANDS
from ..config import DOMAINS, LLM_API_KEY, LLM_PROVIDER_NAME
from ..services.session_messages import DOMAIN_LABELS
from ..voice_config import Edition
from .chat import Chat
from .devices import Devices
from .lab import Job, fork, scenario
from .provider import probe
from .scenarios import CASES
from .settings import MODELS, Drafts, compare

STATIC = Path(__file__).with_name("static")


class Studio:
    def __init__(self, key, drafts, wifi=""):
        self.devices = Devices(drafts.db, key, wifi)
        self.drafts = drafts
        self.chats = {}
        self.jobs = {}
        self.dispatcher = handlers.router.parent_router
        if self.dispatcher is None:
            self.dispatcher = Dispatcher()
            self.dispatcher.include_router(handlers.router)

    def chat(self, request):
        chat = self.chats.get(request.match_info["cid"])
        if chat is None:
            raise web.HTTPNotFound(text="Тестовый чат завершён.")
        return chat

    @web.middleware
    async def local_access(self, request, handler):
        self.devices.check_origin(request)
        if request.method not in {"HEAD", "GET"} and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        if request.path.startswith("/api/") and request.path != "/api/login":
            if not self.devices.authorized(request):
                raise web.HTTPUnauthorized(text="В этом браузере нужно войти на стенд.")
        try:
            response = await handler(request)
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
        return self.devices.logout(request)

    async def pair(self, request):
        if request["mobile"]:
            raise web.HTTPForbidden(text="Подключать устройства можно только с компьютера.")
        if request.method == "DELETE":
            self.devices.phone.clear()
            self.devices.invitation = None
            return web.json_response({"ok": True})
        return web.json_response(self.devices.invite())

    async def provider(self, request):
        return web.json_response(await probe(llm._client))

    async def catalog(self, request):
        return web.json_response({
            "wifi": bool(self.devices.wifi), "mobile": request["mobile"],
            "chats": [chat.info() for chat in reversed(self.chats.values())],
            "masks": {k: m.name for k, m in self.drafts.edition.available().items()},
            "provider": LLM_PROVIDER_NAME, "models": MODELS, "llm_ready": bool(LLM_API_KEY),
            "commands": {item.command: item.description for item in BOT_COMMANDS},
        })

    def forget(self, cid):
        for key, job in list(self.jobs.items()):
            if job.source and job.source["chat"] == cid:
                self.jobs.pop(key)
                if not job.task.done():
                    job.cancel()

    async def create_chat(self, request):
        uid = secrets.randbelow(2**48) + 1
        while str(uid) in self.chats:
            uid = secrets.randbelow(2**48) + 1
        chat = Chat(uid)
        chat.on_clear = self.forget
        self.chats[str(uid)] = chat
        return web.json_response(chat.info(), status=201)

    async def submit(self, request):
        chat = self.chat(request)
        data = await body(request)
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
            if type(menu) is not int or value not in {f"ask:{d}" for d in (*DOMAINS, "any")}:
                raise ValueError("Неизвестная кнопка.")
            if menu not in chat.menus:
                raise web.HTTPConflict(text="Этот выбор темы уже завершён.")
            button = (menu, value)
            text = DOMAIN_LABELS.get(value[4:], "Пусть бот выберет сам")
        else:
            text = data.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Введите текст сообщения.")
            text = text.strip()
        turn = chat.submit(self.dispatcher, self.drafts, text, model, mask, button)
        return web.json_response({"turn": turn["id"], "chat": chat.info()}, status=202)

    async def select_model(self, request):
        chat = self.chat(request)
        model = (await body(request)).get("model")
        if not isinstance(model, str) or model not in MODELS:
            raise ValueError("Выберите модель из списка.")
        chat.model = model
        return web.json_response(chat.info())

    async def events(self, request):
        chat = self.chat(request)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        await response.prepare(request)
        queue = asyncio.Queue(maxsize=128)
        chat.listeners.add(queue)
        try:
            snapshot = json.dumps({**chat.info(), "turns": chat.turns}, ensure_ascii=False)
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
            self.drafts.save(data)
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
        edition = Edition.model_validate(data["edition"])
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
        return web.json_response([*CASES, *records] if kind == "case" else records)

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
        if not job:
            raise web.HTTPNotFound(text="Эксперимент завершён.")
        return job

    async def job_action(self, request):
        job = self.job(request)
        data = await body(request)
        action = data.get("action")
        if action == "stop":
            if not job.task.done():
                job.cancel()
        elif action == "retry":
            job.retry(data["index"])
        elif action == "vote":
            job.score(data["winner"])
        elif action == "fork" and type(job.vote) is int:
            uid = secrets.randbits(48) + 1
            while str(uid) in self.chats:
                uid = secrets.randbits(48) + 1
            chat = Chat(uid)
            chat.on_clear = self.forget
            await fork(job.snapshot, job.choices[job.vote], job.state["variants"][job.vote], chat)
            chat.turns[-1]["steps"] = job.shared + chat.turns[-1]["steps"]
            self.chats[str(uid)] = chat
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
            await chat.bot.session.close()
        self.drafts.db.close()


async def body(request):
    data = await request.json()
    if not isinstance(data, dict):
        raise ValueError("Ожидался объект JSON.")
    return data


def create_app(key, draft_path, publication=None, *, wifi=""):
    studio = Studio(key, Drafts(draft_path, publication), wifi)
    app = web.Application(middlewares=[studio.local_access], client_max_size=4_000_000)

    async def asset(request):
        name = request.path.lstrip("/") or "index.html"
        if name == "start-mirror.png":
            return web.FileResponse(STATIC.parents[1] / "assets" / name)
        return web.FileResponse(STATIC / name)

    async def headers(request, response):
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        })
    app.on_response_prepare.append(headers)
    for name in ("", "app.css", "app.js", "editor.js", "studio.js", "lab.js", "controls.js", "guide.js", "articles.js", "help.js", "studio.css", "guide.css", "start-mirror.png", "icons.svg"):
        app.router.add_get("/" + name, asset)
    app.add_routes([
        web.get("/api/provider", studio.provider),
        web.post("/api/pair", studio.pair), web.delete("/api/pair", studio.pair),
        web.post("/api/logout", studio.logout), web.post("/api/login", studio.login), web.get("/api/catalog", studio.catalog),
        web.post("/api/chats", studio.create_chat),
        web.put("/api/chats/{cid}/model", studio.select_model),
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
    return app
