"""Один эксперимент использует одну модель и снимок настроек на момент отправки."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import zlib

from jiter import from_json

from .. import diary, request_runtime, userctx
from ..config import LLM_PROVIDER_NAME
from ..errors import LLMError
from ..validation import safe_question_text, safe_user_text
from ..voice_config import STEPS
from .diagnostics import check


def preview(task, raw):
    # Декодер отдаёт только опознанное поле JSON, включая незавершённую строку.
    try:
        data = from_json(raw.encode(), partial_mode="trailing-strings")
    except ValueError:
        return ""
    value = data.get("question" if task == "ask" else "reaction") if isinstance(data, dict) else None
    if not isinstance(value, str):
        return ""
    if task == "ask":
        return safe_question_text(value)
    value, _ = safe_user_text(value, limit=2000)
    # Ждём следующий символ после группы знаков: «Правда.!?» ещё может стать вопросом.
    sentences = re.findall(r"[^.!?？]+[.!?？]+(?=[^.!?？])", value)
    return " ".join(s.strip() for s in sentences if "?" not in s and "？" not in s)


class Prepared(Exception):
    """Завершить общую подготовку Arena на границе генерации реплики."""


class Experiment:
    def __init__(self, chat, turn, drafts, mask, *, mirror=False):
        self.chat = chat
        self.turn = turn
        self.uid = chat.uid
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
        self.guard = None

    def manual_voice(self, current, replies):
        self.turn["voice"] = self.mask
        self.turn["steps"].append({"label": "Выбрано вручную", "status": "готово", "result": self.mask})
        self.chat.changed(self.turn)
        return {"mask": self.mask, "reason": "manual", "replies": replies + 1 if current == self.mask else 1}

    def interrupt(self):
        self.turn["status"] = "прервано"
        self.chat.changed(self.turn)

    def failed(self):
        self.turn["status"] = "ошибка"
        if self.turn["preview"]:
            self.turn["partial"] = self.turn["preview"]
            self.turn["preview"] = ""
        if self.turn["steps"] and self.turn["steps"][-1]["status"] == "готово":
            self.turn["steps"][-1]["status"] = "ошибка проверки"
        self.chat.changed(self.turn)

    def _visible(self, value):
        if self.guard is None:
            return value
        if isinstance(value, str):
            if value.startswith("<<<DATA\n") and value.endswith("\nDATA>>>"):
                try:
                    data = json.loads(value.removeprefix("<<<DATA\n").removesuffix("\nDATA>>>"))
                except ValueError:
                    return "〔данные дневника скрыты〕"
                return "<<<DATA\n" + json.dumps(self._visible(data), ensure_ascii=False) + "\nDATA>>>"
            return "〔дословные основания скрыты〕" if self.guard.copies(value) else value
        if isinstance(value, list):
            return [self._visible(item) for item in value]
        if isinstance(value, dict):
            return {k: self._visible(v) for k, v in value.items() if k not in {"quote", "draft_to_rewrite"}}
        return value

    async def generate(self, client, task, messages, default_temperature):
        request_runtime.check()
        if self.mirror and self.guard is None:
            self.guard = diary.QuoteCheck(e["text"] for e in diary.entries())
        temperature = self.edition.temperature(task, self.voice, default_temperature)
        speaking = task in {"reaction", "ask"}
        if speaking:
            self.turn.update(voice=self.voice, task=task, voiceName=self.edition.masks[self.voice].name)
            if self.override is not None:
                temperature = self.override
            if not self.replay:
                # Снимок остаётся на сервере. Будущая ветка не увидит более поздние записи.
                root = userctx.user_root()
                files = {path.relative_to(root): zlib.compress(path.read_bytes(), 1)
                         for path in root.rglob("*") if path.is_file() and not path.is_symlink()
                         and path.name != "_request.json" and path.suffix != ".tmp"}
                self.chat.replays[self.turn["id"]] = {
                    "task": task, "messages": messages[1:], "domain": self.domain, "deltas": self.deltas,
                    "files": files, "text": self.turn["input"], "number": self.turn["id"],
                    "history": [{"input": t["input"], "messages": [{"text": m["text"]} for m in t["messages"]],
                                 "id": t["id"], "steps": [], "status": "готово", "preview": ""}
                                for t in self.chat.turns if t["id"] < self.turn["id"]],
                }
                if self.prepare_only:
                    raise Prepared()
        system = messages[0]["content"]
        step = {
            "label": STEPS[task][0], "status": "выполняется", "model": self.model,
            "provider": LLM_PROVIDER_NAME if client is not None else None,
            "revision": self.revision, "prompt_hash": hashlib.sha256(system.encode()).hexdigest()[:8],
            "temperature": temperature, "system": self._visible(system), "input": self._visible(messages[1:]),
        }
        step["task"] = task
        if speaking:
            step["sections"] = self.edition.sections(task, self.voice)
        self.turn["steps"].append(step)
        self.chat.changed(self.turn)
        started = time.monotonic()
        try:
            if client is None:
                detail = "Задайте OPENROUTER_API_KEY или AITUNNEL_API_KEY в .env и пересоздайте сервис web."
                step.update(status="ошибка", result=detail)
                raise LLMError(detail, user_message=detail)
            options = dict(model=self.model, messages=messages, temperature=temperature,
                           response_format={"type": "json_object"})
            if speaking:
                stream = await client.chat.completions.create(**options, stream=True,
                                                              stream_options={"include_usage": True})
                raw = ""
                async with stream:
                    async for chunk in stream:
                        request_runtime.check()
                        self.usage(step, chunk)
                        if not chunk.choices:
                            continue
                        raw += chunk.choices[0].delta.content or ""
                        visible = preview(task, raw)
                        if visible and visible != self.turn["preview"]:
                            self.turn["preview"] = visible
                            self.chat.emit("preview", {"id": self.turn["id"], "text": visible})
            else:
                reply = await client.chat.completions.create(**options)
                self.usage(step, reply)
                raw = reply.choices[0].message.content or ""
            request_runtime.check()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON object required")
            step.update(status="готово", result=self._visible(data))
            if speaking:
                from .. import llm

                field = "question" if task == "ask" else "reaction"
                final = (llm.validated_question(dict(data), self.domain)[field] if task == "ask"
                         else llm.validated_reaction(data))
                rules = {**self.edition.speech, **self.edition.masks[self.voice].speech}
                step["final"] = final
                step["checks"] = check(final, task, rules, str(data.get(field, "")))
                self.turn["checks"] = step["checks"]
            if task == "diary-mirror":
                # Отклонённые целые черновики также не попадают в браузер.
                step["result"] = "Текст передан на проверку совпадений."
            return data
        except asyncio.CancelledError:
            step["status"] = "прервано"
            raise
        except LLMError:
            raise
        except Exception as exc:
            if task in {"ask", "reaction"} and self.turn["preview"]:
                self.turn["partial"] = self.turn["preview"]
                self.turn["preview"] = ""
            status = getattr(exc, "status_code", None)
            detail = f"HTTP {status}" if isinstance(status, int) else (
                "Некорректный JSON" if isinstance(exc, (ValueError, IndexError)) else "Ошибка соединения"
            )
            step.update(status="ошибка", result=detail)
            raise LLMError(detail, user_message=f"{step['label']}: {detail}.") from None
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
