"""Личный тестовый диалог и локальный транспорт для штатного роутера aiogram."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update, User

from .. import model_context, request_runtime, session, userctx, vault
from ..config import TELEGRAM_BOT_TOKEN
from ..services import apples
from .generation import Experiment
from .settings import DEFAULT_MODEL

RETENTION_MS = 30 * 24 * 60 * 60 * 1000
DIARY_COMMAND = "Написать страницу дневника Лизы · только в студии"


def now_ms():
    return int(time.time() * 1000)


def variant_buttons(edition, *, offer=False):
    # В студии достаточно места для полных названий из редактора промптов.
    moods = edition.moods
    controls = [{"label": "Контекст", "value": "ctx:open"}]
    if offer:
        controls.append({"label": "Ответить заново", "value": "ctx:redo"})
    return [{"label": moods[key][0] if key else apples.ANOTHER_LABEL, "value": data, "mood": key}
            for data, key in edition.variants.items()] + controls


def set_buttons(message, markup, edition):
    buttons = [{"label": b.text, "value": b.callback_data}
               for row in markup.inline_keyboard for b in row if b.callback_data]
    values = {b["value"] for b in buttons}
    if apples.ANOTHER in values:
        message.pop("contextMenu", None)
        buttons = variant_buttons(edition, offer="ctx:redo" in values)
    elif any(value.startswith("ctx:") for value in values):
        message["contextMenu"] = True
    message["buttons"] = buttons


def styles(entities):
    return [{"type": mark.type, "offset": mark.offset, "length": mark.length}
            for mark in entities or () if mark.type != "pre"]


def content(method):
    rich = getattr(method, "rich_message", None)
    if rich:
        folder = rich["blocks"][0]
        return folder["summary"] + "\n" + folder["blocks"][0]["text"], []
    if method.__api_method__ == "sendPhoto":
        return method.caption, method.caption_entities
    return method.text, method.entities


class LocalTransport(BaseSession):
    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise RuntimeError("Загрузка внешних файлов отключена")
        yield

    async def make_request(self, bot, method, timeout=None):
        active = model_context.experiment.get()
        chat, turn = active.chat, active.turn
        name = method.__api_method__
        if name == "sendChatAction":
            chat.show_waiting(turn["id"], None, "печатает…", form="typing")
            return True
        if name == "getMe":
            return User(id=bot.id, is_bot=True, first_name="Яблонная", username="yablonnaya_web_bot")
        if name in {"editMessageText", "deleteMessage"} and chat.waiting:
            if method.message_id == chat.waiting["message_id"]:
                if name == "editMessageText":
                    chat.show_waiting(chat.waiting["id"], method.message_id, *content(method))
                else:
                    chat.show_waiting(chat.waiting["id"], method.message_id, "")
                return True
        if name == "editMessageReplyMarkup" and method.reply_markup:
            active.markup = method.reply_markup
            return True
        if name in {"deleteMessage", "editMessageReplyMarkup"}:
            chat.remove_output(method.message_id)
            return True
        if name == "answerCallbackQuery":
            if method.text:
                turn["messages"].append({"id": chat.allocate(), "text": method.text})
                chat.changed(turn)
            return True
        if name in {"setMyCommands", "editMessageText"}:
            return True
        if name not in {"sendMessage", "sendPhoto", "sendRichMessage"} or method.chat_id != chat.uid:
            raise ValueError("Этот метод недоступен локальному чату.")
        number = chat.allocate()
        text, entities = content(method)
        if getattr(method, "parse_mode", None) == "HTML":
            text = html.unescape(re.sub(r"</?(?:i|code)>", "", text))
        if turn["input"].split(maxsplit=1)[0].split("@")[0].lower() == "/help" and "/ask" in text:
            text += "\n\n/dnevnik — " + DIARY_COMMAND
        message = chat.message(number, text)
        if name in {"sendMessage", "sendRichMessage"} and method.disable_notification is True:
            request = request_runtime.current()
            if request and request.waiting and request.waiting.message_id is None:
                chat.show_waiting(turn["id"], number, text, entities)
            return message
        output = {"id": number, "text": text}
        if (parent := getattr(method, "reply_parameters", None)) and parent.quote:
            output["quote"] = {"text": parent.quote, "entities": styles(parent.quote_entities)}
        if marks := styles(entities):
            output["entities"] = marks
        if name == "sendRichMessage":
            output["form"] = "folder"
        if any(entity.type == "pre" for entity in entities or ()):
            output["preformatted"] = True
        if name == "sendPhoto":
            output["photo"] = "/" + method.photo.filename
        if getattr(method, "reply_markup", None):
            set_buttons(output, method.reply_markup, active.edition)
            chat.menus[number] = (active.mask, turn["model"])
        turn["messages"].append(output)
        chat.last_at = now_ms()
        turn["preview"] = ""
        chat.changed(turn)
        return message


class Chat:
    def __init__(self, uid, mode="owner"):
        self.uid = uid
        self.mode = mode
        self.phone = False
        self.simulation = None
        self.virtual_time = None
        self.title = "Новый чат"
        self.model = DEFAULT_MODEL
        self.reaction_mask = None
        self.turns = []
        self.replays = {}
        self.on_clear = None
        self.last_failure = None
        self.menus = {}
        self.next_id = 1
        self.last_at = now_ms()
        self.renamed = False
        self.history = None
        self.cleared = False
        self.listeners = set()
        self.waiting = None
        self.tasks = set()
        self.book_lock = asyncio.Lock()
        self.diary_enabled = False
        self.bot = Bot(TELEGRAM_BOT_TOKEN, session=LocalTransport())
        userctx.set_user(uid)
        vault.ensure_layout()

    def allocate(self):
        number = self.next_id
        self.next_id += 1
        return number

    def save(self, *turns, checkpoint=False):
        if self.history and not self.cleared:
            self.history.save(self, turns, checkpoint=checkpoint)

    def replay(self, number):
        snapshot = self.replays[number]
        return snapshot if snapshot is not None else self.history.replay(self.uid, number)

    def info(self):
        # Имя берём из версии готового ответа. Поздние правки маски не меняют историю.
        voice = next((turn["voiceName"] for turn in reversed(self.turns)
                      if turn.get("status") == "готово" and turn.get("voiceName")), None)
        return {"id": str(self.uid), "mode": self.mode, "title": self.title, "model": self.model, "voiceName": voice,
                "reactionMask": self.reaction_mask,
                "diaryEnabled": self.diary_enabled,
                "lastAt": self.last_at, "expiresAt": self.last_at + RETENTION_MS}

    def message(self, number, text):
        return Message.model_validate({
            "message_id": number, "date": datetime.now(timezone.utc),
            "chat": {"id": self.uid, "type": "private"}, "text": text,
            "from": {"id": self.uid, "is_bot": False,
                     "first_name": "Пользователь" if self.mode == "public" else "Владелец"},
        }).as_(self.bot)

    def emit(self, event, payload):
        frame = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        for queue in list(self.listeners):
            if queue.full():
                # Медленный браузер получает актуальный снимок при переподключении.
                self.listeners.remove(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(frame)

    def changed(self, turn):
        if any(item is turn for item in self.turns):
            self.emit("turn", turn)

    def show_waiting(self, turn_id, message_id, text, entities=None, form=None):
        # Снимки истории пишутся и посреди генерации. Находка живёт только в потоке чата.
        request = request_runtime.current()
        finding = request and request.waiting
        frame = {"id": turn_id, "message_id": message_id, "text": text,
                 "kind": getattr(finding, "kind", "files"), "entities": styles(entities),
                 "form": form or getattr(finding, "form", "terminal")}
        self.waiting = frame if text else None
        self.emit("waiting", frame)

    def refresh_variants(self, edition):
        # При восстановлении другой редакции остаётся видна уже написанная реплика.
        if not self.menus:
            return
        for turn in reversed(self.turns):
            for message in turn["messages"]:
                if (message["id"] in self.menus and turn.get("disposition") in apples.MOODS
                        and not message.get("contextMenu")):
                    offer = any(b["value"] == "ctx:redo" for b in message["buttons"])
                    message["buttons"] = variant_buttons(edition, offer=offer)
                    self.changed(turn)

    def remove_output(self, number):
        if self.menus.pop(number, None) is not None:
            for turn in self.turns:
                for message in turn["messages"]:
                    if message.get("id") == number:
                        message.pop("buttons", None)
                        self.save(turn)
                        self.changed(turn)
                        return

    def clear(self, turn):
        self.waiting = None
        self.cleared = True
        self.diary_enabled = False
        self.reaction_mask = None
        self.renamed = False
        if self.history:
            self.history.erase(self.uid, runtime=False)
        self.last_failure = None
        self.turns[:] = [turn]
        self.replays.clear()
        if self.on_clear:
            self.on_clear(str(self.uid))
        self.menus.clear()
        self.title = "Новый чат"
        self.emit("snapshot", {**self.info(), "turns": self.turns, "cleared": True})

    async def edit_context(self, dispatcher, drafts, source, message, value):
        # У aiogram свой временный контейнер. У исходного хода меняется только клавиатура.
        number = self.allocate()
        update = Update(update_id=number, callback_query={
            "id": str(number), "from": self.message(number, "").from_user, "chat_instance": str(self.uid),
            "message": self.message(message["id"], message["text"]), "data": value,
        })
        active = Experiment(self, dict(source), drafts, apples.MASK)
        active.markup = None
        token = model_context.experiment.set(active)
        try:
            await dispatcher.feed_update(self.bot, update)
            if not active.markup:
                return False
            set_buttons(message, active.markup, drafts.edition)
            self.save(source, checkpoint=True)
            self.changed(source)
            return True
        finally:
            model_context.experiment.reset(token)

    def submit(self, dispatcher, drafts, text, model, mask, button=None):
        number = self.allocate()
        message = self.message(number, text)
        command = text.split(maxsplit=1)[0].partition("@")[0].lower()
        if button:
            menu, value = button
            mask, model = self.menus.get(menu, (None, model))
            update = Update(update_id=number, callback_query={
                "id": str(number), "from": message.from_user, "chat_instance": str(self.uid),
                "message": self.message(menu, "Выбери тему:"), "data": value,
            })
        else:
            self.model = model
            if not text.lstrip().startswith("/") and not drafts.edition.reaction.auto_mask:
                mask = drafts.edition.manual_mask(mask or self.reaction_mask)
                self.reaction_mask = mask
            update = Update(update_id=number, message=message)
        # В черновике браузера и открытом меню может остаться голос только для записей.
        # Вопрос тогда получает штатный автовыбор, закреплённую маску чата сохраняем.
        if isinstance(drafts.edition, apples.AppleEdition):
            mask = self.reaction_mask = apples.MASK
        elif (button or command == "/ask") and mask not in drafts.edition.available(task="ask"):
            mask = None
        turn = {"id": number, "input": text, "model": model, "mask": mask, "status": "выполняется",
                "preview": "", "messages": [], "steps": []}
        if button and button[1].startswith("ctx:write:"):
            turn["confirmed"] = True
        if button and (button[1] in apples.VARIANTS or button[1] == "ctx:redo"):
            turn["variant"] = True
            if button[1] not in {apples.ANOTHER, "ctx:redo"}:
                turn["manualDisposition"] = True
        if self.cleared:
            self.turns.clear()
            self.cleared = False
            self.emit("snapshot", {**self.info(), "turns": []})
        previous = None
        if self.last_failure:
            previous = self.last_failure[1].turn
            previous.pop("retryable", None)
            self.changed(previous)
            self.last_failure = None
        self.turns.append(turn)
        if len(self.turns) == 1 and not self.renamed:
            self.title = text[:48]
        self.last_at = now_ms()
        active = Experiment(self, turn, drafts, mask, mirror=command == "/mirror")
        self.save(*([previous, turn] if previous else [turn]))
        self.changed(turn)
        return self._start(dispatcher, update, active)

    def retry(self, dispatcher, number):
        # Повторяем именно последний update, пока его raw ещё ожидает ответа.
        if not self.last_failure or self.tasks or self.turns[-1]["id"] != number:
            return False
        update, old = self.last_failure
        if old.retry_prepared:
            userctx.set_user(self.uid)
            current = session.get()
            if not current or current.pending_answer_event_id != old.retry_prepared["event"]["event_id"]:
                return False
        self.last_failure = None
        turn = old.turn
        self.replays.pop(number, None)
        turn.update(steps=[], messages=[], status="выполняется", preview="", retryable=False)
        turn.pop("partial", None)
        snapshot = SimpleNamespace(edition=old.edition, revision=old.revision)
        active = Experiment(self, turn, snapshot, old.mask, mirror=old.mirror)
        active.is_retry = True
        active.retry_prepared = old.retry_prepared
        active.saved_mood = old.saved_mood
        self.save(turn)
        self.changed(turn)
        self._start(dispatcher, update, active)
        return True

    def _start(self, dispatcher, update, active):
        task = asyncio.create_task(self._dispatch(dispatcher, update, active))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return active.turn

    async def _dispatch(self, dispatcher, update, active):
        turn = active.turn
        token = model_context.experiment.set(active)
        userctx.set_user(self.uid)
        try:
            await dispatcher.feed_update(self.bot, update)
            if turn["status"] == "выполняется":
                turn["status"] = "готово"
            current = session.get()
            if not active.apple_mode and current and turn["messages"] and any(s["label"] in {"Вопрос Лизы", "Реакция Лизы"}
                                                    and s["status"] == "готово" for s in turn["steps"]):
                turn["voice"] = current.voice_mask
        except asyncio.CancelledError:
            active.interrupt()
            raise
        except Exception:
            turn["status"] = "ошибка"
            turn["messages"].append({"id": self.allocate(), "text": "Не удалось обработать сообщение."})
        finally:
            if self.waiting and self.waiting["id"] == turn["id"]:
                self.show_waiting(turn["id"], self.waiting["message_id"], "")
            if (turn["status"] == "ошибка" and turn["steps"] and self.turns[-1] is turn
                    and (active.retry_prepared or update.callback_query or turn["input"].startswith("/"))):
                turn["retryable"] = True
                self.last_failure = (update, active)
            if turn["status"] == "готово" and any(
                s["status"] == "ошибка" and s.get("task") != "lisa_memory" for s in turn["steps"]
            ):
                turn["status"] = "ошибка шага"
            model_context.experiment.reset(token)
            if any(item is turn for item in self.turns):
                if turn["status"] == "готово" and turn["messages"] and active.exhibit:
                    # Только принятая и отправленная реакция становится приобретением.
                    turn["exhibit"] = {**active.exhibit, "created": now_ms()}
                try:
                    self.save(turn, checkpoint=True)
                except (OSError, sqlite3.Error):
                    logging.exception("Ошибка записи истории веб-чата")
                    self.emit("warning", "Последний ответ не сохранён. Проверь свободное место на диске стенда.")
                self.changed(turn)
                self.emit("info", self.info())
