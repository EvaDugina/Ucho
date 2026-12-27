"""Один эксперимент использует одну модель и снимок настроек на момент отправки."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import zlib

from jiter import from_json

from .. import request_runtime, userctx
from ..config import LLM_PROVIDER_NAME
from ..errors import LLMUnavailable
from ..lisa_text import MAX_SENTENCES, paragraph, sentence_count
from ..llm_schema import Completion
from ..services import apples
from ..voice_config import STEPS
from .diagnostics import check
from .provider import failure

PRIVATE_STEPS = {"lisa-diary": "Дневник Лизы", "collection-tour": "Экскурсия"}


def preview(task, raw):
    # В дневнике ждём конца поля text. Оборванный фрагмент длинной записи
    # не должен появиться в чате, пока модель готовит повтор.
    entry = task in {"lisa_reaction", "lisa_entry"}
    try:
        data = from_json(raw.encode(), partial_mode=True if entry else "trailing-strings")
    except ValueError:
        return ""
    field = "text" if entry or task == "lisa_dialogue" else "question" if task == "ask" else "reaction"
    value = data.get(field) if isinstance(data, dict) else None
    if not isinstance(value, str):
        return ""
    if entry:
        text = paragraph(value)
        return text if sentence_count(text) <= MAX_SENTENCES else ""
    if task in {"ask", "lisa_dialogue"}:
        return value
    # До финала показываем только завершённые предложения, сохраняя исходный текст.
    ends = list(re.finditer(r"[.!?？…]+(?=[^.!?？…])", value))
    return value[:ends[-1].end()] if ends else ""


class Prepared(Exception):
    """Завершить общую подготовку Arena на границе генерации реплики."""


def analysis_file(path):
    return path.parts[0] in {"_session.json", "01_mood"}


def snapshot_files(*, analysis_only=False):
    root = userctx.user_root()
    return {path.relative_to(root): zlib.compress(path.read_bytes(), 1)
            for path in root.rglob("*") if path.is_file() and not path.is_symlink()
            and path.name not in {"_request.json", "requests.sqlite3"} and path.suffix != ".tmp"
            and (not analysis_only or analysis_file(path.relative_to(root)))}


class Experiment:
    def __init__(self, chat, turn, drafts, mask, *, mirror=False):
        self.chat = chat
        self.turn = turn
        self.uid = chat.uid
        self.owner = getattr(chat, "mode", "owner") == "owner"
        self.mask = mask
        # В браузере ID стабилен между запусками. AITunnel принимает короткие имена.
        model = turn["model"]
        self.model = model.split("/", 1)[-1] if LLM_PROVIDER_NAME == "AITunnel" else model
        self.edition = drafts.edition
        self.voice = mask
        self.domain = None
        self.deltas = []
        self.prepare_only = False
        self.replay = False
        self.override = None
        self.turn["revision"] = drafts.revision
        self.turn["traits"] = dict(self.edition.traits)
        self.revision = drafts.revision
        self.mirror = mirror
        self.unavailable = None
        self.answer_recorded = False
        self.retry_prepared = None
        self.is_retry = False
        self.saved_mood = None
        self.before = None
        self.context = None
        self.exhibit = None
        self.apple_mode = None
        self.apple_sections = None

    def before_analysis(self, context):
        # Для другого состава запроса возвращаем только изменяемую часть снимка
        # к моменту после raw, до появления текущей оценки и решения о маске.
        self.context = context
        self.before = snapshot_files(analysis_only=True)

    def manual_voice(self, current, replies):
        self.turn["voice"] = self.mask
        self.turn["steps"].append({"label": "Выбрано вручную", "status": "готово", "result": self.mask})
        self.chat.changed(self.turn)
        return {"mask": self.mask, "reason": "manual", "replies": replies + 1 if current == self.mask else 1}

    def interrupt(self):
        # Отмена ожидания возможна уже после доставки и полной записи ответа.
        self.turn["status"] = "готово" if self.answer_recorded else "прервано"
        self.chat.changed(self.turn)

    def failed(self):
        request = request_runtime.current()
        if request:
            self.retry_prepared = request.prepared
        self.turn["status"] = "ошибка"
        if self.turn["preview"]:
            self.turn["partial"] = self.turn["preview"]
            self.turn["preview"] = ""
        self.chat.changed(self.turn)

    def format_error(self, *, retry):
        step = self.turn["steps"][-1]
        step.update(status="повтор" if retry else "ошибка", result="Неверный формат ответа")
        self.turn["preview"] = ""
        self.chat.changed(self.turn)

    def accept(self, task, data):
        step = self.turn["steps"][-1]
        # Дневник и промежуточные разборы не дублируем в технической трассировке.
        step.update(status="готово", result="Данные дневника скрыты." if self.mirror else data)
        if task in {apples.CHOOSE_TASK, "lisa_memory", "group_choice"}:
            self.chat.changed(self.turn)
            return
        if self.apple_mode or task in {"ask", "reaction"}:
            if task == "reaction" and self.voice == "collector" and not self.replay:
                self.exhibit = data.get("exhibit")
            final = data["text" if self.apple_mode else "question" if task == "ask" else "reaction"]
            step["final"] = final
            dialogue = task == "lisa_dialogue" or self.apple_mode in apples.DIALOGUE_MODES
            if self.apple_mode:
                task = self.apple_mode
                self.turn["mood"] = data["mood"]
            rules = (self.edition.speech_rules(task, self.voice, dialogue=True) if dialogue
                     else self.edition.speech_rules(task, self.voice))
            try:
                checks = check(final, "entry" if self.apple_mode else task, rules)
            except Exception:
                # Диагностика стиля не должна блокировать реплику или сравнение.
                checks = {"issues": ["Подсказки недоступны"], "sentences": 0, "words": len(final.split())}
            step["checks"] = self.turn["checks"] = checks
        self.chat.changed(self.turn)

    async def generate(self, client, task, messages, default_temperature):
        request_runtime.check()
        if self.unavailable:
            raise self.unavailable
        auxiliary = task in {apples.CHOOSE_TASK, "lisa_memory", "group_choice"}
        mode = task if auxiliary else self.apple_mode or task
        temperature = default_temperature if auxiliary else self.edition.temperature(mode, self.voice, default_temperature)
        # Группа отправляет только подтверждённое целое сообщение, без личного снимка Arena.
        speaking = mode in {"reaction", "ask"} and self.chat.mode != "group"
        if task == "miniature":
            self.turn["voiceName"] = "Миниатюра"
        if speaking:
            self.turn.update(voice=self.voice, task=mode, voiceName=self.edition.masks[self.voice].name)
            if self.override is not None:
                temperature = self.override
            if not self.replay and not getattr(self.chat, "phone", False):
                # Снимок остаётся на сервере. Будущая ветка не увидит более поздние записи.
                self.chat.replays[self.turn["id"]] = {
                    "task": mode, "messages": messages[1:], "domain": self.domain, "deltas": self.deltas,
                    "files": snapshot_files(), "text": self.turn["input"], "number": self.turn["id"],
                    "before": self.before, "context": self.context,
                }
                if self.apple_mode:
                    data = json.loads(messages[1]["content"])
                    self.chat.replays[self.turn["id"]].update(
                        text=data["message"], day_part=data.get("day_part"), apples=True,
                        answerContext=self.turn.get("answerContext"),
                        dialogue=({k: data[k] for k in ("history", "reply", "memories") if k in data}
                                  if task == "lisa_dialogue" else None),
                    )
                if self.prepare_only:
                    raise Prepared()
        elif self.apple_mode:
            self.turn.update(voice=self.voice, voiceName=self.edition.masks[self.voice].name)
        system = messages[0]["content"]
        step = {
            "label": ("Выбор настроения" if task == apples.CHOOSE_TASK else
                      "Выбор адресата" if task == "group_choice" else
                      "Память разговора" if task == "lisa_memory" else
                      "Разговор с Лизой" if task == "lisa_dialogue" else apples.STEPS[mode][0] if self.apple_mode
                      else PRIVATE_STEPS[task] if task in PRIVATE_STEPS else STEPS[task][0]),
            "status": "выполняется", "model": self.model,
            "provider": LLM_PROVIDER_NAME if client is not None else None,
            "revision": self.revision, "prompt_hash": hashlib.sha256(system.encode()).hexdigest()[:8],
            "temperature": temperature, "system": system,
            "input": "Данные дневника скрыты." if self.mirror else messages[1:],
        }
        step["task"] = mode
        if self.apple_mode or task == "lisa_memory":
            step["sections"] = self.apple_sections
            if task == "lisa_memory":
                step["promptPath"] = apples.MEMORY
            elif task == "group_choice":
                step["promptPath"] = apples.GROUP_CHOICE
            elif task == apples.CHOOSE_TASK:
                step["promptPath"] = apples.CHOOSER if "Режим" in self.apple_sections else apples.DIALOGUE_CHOOSER
            elif task == "lisa_dialogue":
                step["promptPath"] = apples.DIALOGUE
        elif speaking:
            step["sections"] = self.edition.sections(task, self.voice)
        self.turn["steps"].append(step)
        # Raw и ожидающее событие должны пережить остановку между вызовами провайдера.
        # Групповой журнал уже записан в Store. Трасса не должна дублировать отзываемые тексты в SQLite.
        if task not in PRIVATE_STEPS and self.chat.mode != "group":
            self.chat.save(self.turn, checkpoint=True)
        self.chat.changed(self.turn)
        started = time.monotonic()
        try:
            if client is None:
                detail = "Задайте OPENROUTER_API_KEY или AITUNNEL_API_KEY в .env и пересоздайте сервис web."
                step.update(status="ошибка", result=detail)
                self.unavailable = LLMUnavailable(detail, user_message=detail)
                raise self.unavailable
            options = dict(model=self.model, messages=messages, temperature=temperature,
                           response_format={"type": "json_object"})
            if speaking:
                stream = await client.chat.completions.create(**options, stream=True,
                                                              stream_options={"include_usage": True})
                raw = ""
                request_id = None
                async with stream:
                    async for chunk in stream:
                        request_runtime.check()
                        self.usage(step, chunk)
                        request_id = getattr(chunk, "id", None) or request_id
                        if not chunk.choices:
                            continue
                        raw += chunk.choices[0].delta.content or ""
                        visible = preview(task, raw)
                        if visible and visible != self.turn["preview"]:
                            self.turn["preview"] = visible
                            self.chat.emit("preview", {"id": self.turn["id"], "text": visible})
                completion = Completion(raw, self.model, request_id)
            else:
                reply = await client.chat.completions.create(**options)
                self.usage(step, reply)
                completion = Completion.from_response(reply, self.model)
            request_runtime.check()
            step["request_id"] = completion.request_id
            return completion
        except asyncio.CancelledError:
            step["status"] = "прервано"
            raise
        except LLMUnavailable:
            raise
        except Exception as exc:
            if speaking and self.turn["preview"]:
                self.turn["partial"] = self.turn["preview"]
                self.turn["preview"] = ""
            category, detail = failure(exc)
            step.update(status="ошибка", result=detail, error=category, http=getattr(exc, "status_code", None))
            failure_info = LLMUnavailable(category, user_message=f"{LLM_PROVIDER_NAME} · {step['label']}. {detail}")
            if task != "lisa_memory":
                self.unavailable = failure_info
            raise failure_info from None
        finally:
            step["ms"] = round((time.monotonic() - started) * 1000)
            self.chat.changed(self.turn)

    @staticmethod
    def usage(step, response):
        usage = getattr(response, "usage", None)
        if usage:
            step["tokens"] = getattr(usage, "total_tokens", None)
            cost = getattr(usage, "cost", None)
            if isinstance(cost, (int, float)):
                step["cost"] = cost
