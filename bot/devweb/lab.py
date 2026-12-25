"""Повторы, сравнения и прогоны. Временный контекст живёт только в web."""
from __future__ import annotations

import asyncio
import copy
import json
import re
import secrets
import shutil
import zlib
from collections import Counter
from contextlib import asynccontextmanager

from .. import llm, model_context, session, session_log, userctx, vault
from ..errors import LLMUnavailable
from ..services import apples, conversation_service, garden_time, session_messages
from ..services.answer_service import apply_processed
from ..voice_config import TRAITS
from .chat import Chat
from .generation import Experiment, Prepared, analysis_file
from .scenarios import CASES
from .settings import MODELS


def choice(drafts, item):
    if not isinstance(item, dict) or item.get("model") not in MODELS:
        raise ValueError("Выберите модель.")
    snap = drafts.snapshot(item.get("revision"))
    mask = item.get("mask")
    if mask not in snap.edition.available():
        raise ValueError("Маска недоступна в выбранной версии.")
    temp = item.get("temperature")
    if temp is not None and (type(temp) not in (int, float) or not 0 <= temp <= 2):
        raise ValueError("Температура должна быть от 0 до 2.")
    if item.get("traits"):
        data = snap.edition.model_dump()
        data["traits"] = {key: item["traits"].get(key) for key in TRAITS}
        snap.edition = drafts.edition_type.model_validate(data)
    return snap, {"model": item["model"], "revision": snap.revision, "mask": mask,
                  "voiceName": snap.edition.masks[mask].name, "temperature": temp,
                  "traits": snap.edition.traits}


@asynccontextmanager
async def isolated():
    uid = secrets.randbits(48) + 1
    while userctx.root_for(uid).exists():
        uid = secrets.randbits(48) + 1
    chat = Chat(uid)
    try:
        yield chat
    finally:
        userctx.set_user(uid)
        session.clear()
        await chat.bot.session.close()
        # Только созданная для этого опыта директория в tmpfs.
        shutil.rmtree(userctx.root_for(uid), ignore_errors=True)


def blank(item, number=1):
    return {**item, "id": number, "steps": [], "preview": "", "messages": [], "status": "выполняется"}


def preparation_key(edition):
    opts = edition.reaction
    return (edition.reaction_options is not None, opts.mood, opts.process, opts.history,
            opts.previous, opts.profile, opts.source, opts.guidance)


def restore_files(root, files):
    for path, content in files.items():
        target = root / path
        if not target.resolve().is_relative_to(root.resolve()):
            raise ValueError("Недопустимый путь в снимке.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(zlib.decompress(content))


async def prepare(case, selection, steps, source=None, *, day_part=None):
    """Одинаковый состав данных позволяет подготовить один снимок на несколько вариантов."""
    snap, item = selection
    async with isolated() as chat:
        number = source["number"] if source else 1
        turn = blank(item, number)
        turn.update(input=case["input"], steps=steps)
        engine = Experiment(chat, turn, snap, item["mask"])
        engine.prepare_only = True
        token = model_context.experiment.set(engine)
        try:
            if isinstance(snap.edition, apples.AppleEdition):
                session.start()
                dialogue = source.get("dialogue") if source else {}
                saved = source.get("answerContext") if source else None
                if saved:
                    turn["answerContext"] = saved
                conversation_service.prepare_probe_answer(
                    case["input"], event_kind="note", message_id=number,
                    metadata={"dialogue": dialogue is not None, "day_part": day_part},
                )
                await apples.generate("reaction", text=case["input"], day_part=day_part, dialogue=dialogue,
                                      context=saved["data"] if saved else None)
            if source:
                files = source["files"]
                if source.get("before") is not None:
                    files = {**{p: b for p, b in files.items() if not analysis_file(p)}, **source["before"]}
                restore_files(userctx.user_root(), files)
                if not session.restore_all(only_uid=chat.uid):
                    raise ValueError("Не удалось восстановить исходную запись.")
                current = session.get()
                current.pending_voice = None
                event = session_log.find_event(current.pending_answer_event_id)
                if not event:
                    raise ValueError("Исходная запись не найдена.")
                # До появления снимков «до анализа» оценка уже была записана.
                if source.get("before") is None and snap.edition.reaction.mood:
                    engine.saved_mood = saved_mood(source)
                await conversation_service.process_probe_answer(
                    event["text"], raw_event_id=event["event_id"], event_kind=event["kind"],
                    question="(свободная заметка)" if event["kind"] == "note" else current.last_question,
                    domain_hint=source["domain"], metadata=event.get("metadata"),
                    session_context_snapshot=source.get("context"), q_num=event.get("q_num"),
                )
            elif case["task"] == "ask":
                session.start(domain="everyday")
                hint = case["input"]
                if case.get("context"):
                    hint = case["context"] + "\n" + hint
                await llm.ask_next(hint=hint, mask=item["mask"])
            else:
                session.start(domain="everyday")
                await conversation_service.process_probe_answer(
                    case["input"], question="(свободная заметка)", event_kind="note",
                    session_context_snapshot=case.get("context") or None, message_id=1,
                )
        except Prepared:
            return chat.replays[number]
        finally:
            model_context.experiment.reset(token)
    raise ValueError("Не удалось подготовить контекст.")


def saved_mood(snapshot):
    for message in snapshot["messages"]:
        match = re.search(r"<<<CURRENT_MESSAGE_ANALYSIS\n(.*?)\nCURRENT_MESSAGE_ANALYSIS>>>",
                          message["content"], flags=re.S)
        if match:
            return json.loads(match[1]).get("current_mood")
    return None


def replay_input(snapshot, edition):
    """Убрать оценки из замороженного ввода, в том числе из архивов старых версий."""
    if edition.mood_enabled and (snapshot.get("task") == "ask" or edition.reaction.mood):
        return snapshot["messages"]

    def redact(match):
        prefix, label, body = match.groups()
        if label == "PROFILE_CONTEXT":
            # current.md дописывается после профиля, иногда без самого профиля.
            body = re.split(r"(?:^|\n)---\nanalyzed_at:", body, maxsplit=1)[0]
            if not body:
                return ""
        else:
            analysis = json.loads(body)
            analysis.pop("current_mood", None)
            body = json.dumps(analysis, ensure_ascii=False)
        return prefix + llm._fence_user(body, label)

    # Разделители внутри пользовательского текста экранированы при сборке запроса.
    result = []
    for message in snapshot["messages"]:
        text = re.sub(r"\n\ncurrent_mood — [^\n]*\n<<<CURRENT_MOOD\n.*?\nCURRENT_MOOD>>>",
                      "", message["content"], flags=re.S)
        text = re.sub(r"(\n\nprofile_context — [^\n]*\n|)<<<(PROFILE_CONTEXT|CURRENT_MESSAGE_ANALYSIS)\n(.*?)\n\2>>>",
                      redact, text, flags=re.S)
        result.append({**message, "content": text})
    return result


async def generate(snapshot, selection, turn, notify):
    snap, item = selection
    async with isolated() as chat:
        chat.changed = lambda *_: notify()
        chat.emit = lambda *_: notify()
        engine = Experiment(chat, turn, snap, item["mask"])
        engine.replay = True
        engine.override = item["temperature"]
        engine.domain = snapshot["domain"]
        token = model_context.experiment.set(engine)
        try:
            task = snapshot["task"]
            if isinstance(snap.edition, apples.AppleEdition):
                saved = snapshot.get("answerContext")
                if saved:
                    turn["answerContext"] = saved
                data = await apples.generate("reaction", text=snapshot["text"], day_part=snapshot["day_part"],
                                             dialogue=snapshot.get("dialogue"), context=saved["data"] if saved else None)
                turn.update(answer=data["text"], domain="everyday", status="готово", preview="")
                return
            messages = [{"role": "system", "content": llm._system(task, item["mask"])},
                        *replay_input(snapshot, snap.edition)]
            data = await llm.generate_json(task, messages, .8 if task == "ask" else .5)
            if task == "ask":
                turn.update(answer=data["question"], domain=snapshot["domain"] or data["domain"])
            else:
                turn.update(answer=data["reaction"], domain=snapshot["domain"] or "everyday")
            turn.update(status="готово", preview="")
        finally:
            model_context.experiment.reset(token)


async def fork(snapshot, selection, answer, chat, source=None):
    """Продолжить только выбранную ветку с её журналом, профилем и номером вопроса."""
    snap, item = selection
    root = userctx.set_user(chat.uid)
    restore_files(root, snapshot["files"])
    number = snapshot["number"]
    chat.next_id = number + 1
    chat.title = snapshot["text"][:48]
    chat.model = item["model"]
    if snapshot["task"] == "reaction":
        chat.reaction_mask = item["mask"]
    turn = copy.deepcopy(answer)
    turn.update(input=snapshot["text"], id=number, messages=[])
    # Копируем только предшествующие реплики. Кнопки выбора темы привязаны к исходному uid.
    if source:
        for previous in source.turns:
            if previous["id"] >= number:
                break
            original = copy.deepcopy(previous)
            for message in original["messages"]:
                message.pop("buttons", None)
            original.pop("retryable", None)
            original.pop("exhibit", None)
            chat.turns.append(original)
            if original["id"] in source.replays:
                chat.replays[original["id"]] = source.replay(original["id"])
    chat.turns.append(turn)
    chat.replays[number] = snapshot
    token = model_context.experiment.set(Experiment(chat, turn, snap, item["mask"]))
    try:
        ask = snapshot["task"] == "ask"
        if ask:
            current = session.start(domain=answer["domain"])
        else:
            restored = session.restore_all(only_uid=chat.uid)
            if not restored:
                raise ValueError("Не удалось восстановить контекст ответа.")
            current = session.get()
            # У повторного варианта pending уже снят после первой успешной отправки.
            source_id = current.pending_answer_event_id or (current.dialogue_input or {}).get("event_id")
            event = session_log.find_event(source_id)
            if snap.edition.reaction.process:
                apply_processed({"personality_delta": snapshot["deltas"]}, raw_event_id=event["event_id"],
                                at=event["ts"])
        voice = {"mask": item["mask"], "reason": "manual",
                 "replies": current.voice_replies + 1 if current.voice_mask == item["mask"] else 1}
        meta = {"voice": voice, **({"source": "ask"} if ask else {})}
        markup = None
        if snapshot.get("dialogue") is not None and not ask:
            from ..apple_telegram import variant_buttons

            if not event:
                raise ValueError("Не удалось восстановить исходную реплику.")
            meta.update(dialogue=True, answer_to=event["event_id"], mode="reaction",
                        day_part=snapshot["day_part"], lisa_mask=answer["disposition"])
            current.pending_voice = None
            current.dialogue_input = snapshot.get("answerContext") or {
                "event_id": event["event_id"], "bot_id": chat.bot.id, "data": snapshot["dialogue"]}
            markup = variant_buttons(answer["disposition"])
        await session_messages.send_question(
            chat.bot, chat.uid, q_num=vault.next_q_num(), domain=answer["domain"],
            text=answer["answer"], plain=not ask, metadata=meta, standalone=bool(meta.get("dialogue")),
            reply_markup=markup,
            reply_to_message_id=None if ask else number,
        )
        if ask:
            current.main_question = answer["answer"]
        current.pending_answer = current.pending_answer_event_id = None
        session.persist_required()
    finally:
        model_context.experiment.reset(token)


class Job:
    def __init__(self, studio, payload, report=False):
        self.studio = studio
        self.id = secrets.token_hex(10)
        self.listeners = set()
        self.snapshot = None
        self.source = payload.get("source")
        self.cases = []
        self.shared = []
        self.prepared = {}
        self.source_key = None
        self.vote = None
        variants = payload.get("variants")
        if not isinstance(variants, list) or len(variants) not in ({1} if report else {1, 2, 3}):
            raise ValueError("Проверьте количество вариантов.")
        self.choices = [choice(studio.drafts, v) for v in variants]
        if report:
            cases = [*CASES, *studio.drafts.records("case")]
            self.cases = [c for c in cases if c["id"] in payload.get("cases", [])]
            if not self.cases:
                raise ValueError("Выберите сценарии.")
            self.case = {}
        elif self.source:
            chat = studio.available_chat(self.source["chat"])
            if not chat or self.source["turn"] not in chat.replays:
                raise ValueError("Контекст сообщения уже недоступен.")
            self.snapshot = chat.replay(self.source["turn"])
            source = next(t for t in chat.turns if t["id"] == self.source["turn"])
            if studio.single and not self.snapshot.get("apples"):
                raise ValueError("Старые ответы доступны только для чтения.")
            if self.snapshot["task"] == "reaction":
                self.source_key = preparation_key(studio.drafts.snapshot(source["revision"]).edition)
            self.case = {"input": self.snapshot["text"], "task": self.snapshot["task"]}
        else:
            self.case = scenario(payload)
        # Закрепляем один момент за сравнением, даже если между вызовами наступит полночь.
        self.day_part = None
        if studio.single:
            self.day_part = (self.snapshot or {}).get("day_part")
            if self.day_part not in garden_time.PARTS and not (self.snapshot or {}).get("answerContext"):
                self.day_part = garden_time.current()
                if self.snapshot:
                    self.snapshot = {**self.snapshot, "day_part": self.day_part}
        # У повтора задачу определяет снимок, у прогона — каждый отмеченный сценарий.
        if any(case["task"] == "ask" for case in self.cases or [self.case]):
            for snap, item in self.choices:
                if item["mask"] not in snap.edition.available(task="ask"):
                    raise ValueError("Для этой маски выберите только сценарии реакций.")
        self.state = {"id": self.id, "status": "выполняется", "case": self.case, "source": self.source,
                      "steps": self.shared, "variants": [blank(v, i) for i, (_, v) in enumerate(self.choices)],
                      "rows": [], "total": len(self.cases)}
        self.task = asyncio.create_task(self.run())
        self.task.add_done_callback(self._cancelled_before_start)

    def _cancelled_before_start(self, task):
        if task.cancelled():
            self.state["status"] = "остановлено"
            self.notify()

    def notify(self):
        for listener in self.listeners:
            listener.set()

    def cancel(self):
        self.task.cancel()
        if not self.cases:
            self.state["status"] = "остановлено"
        self.notify()

    def group(self, index):
        if self.case["task"] == "reaction":
            return preparation_key(self.choices[index][0].edition)
        return None

    def variant_snapshot(self, index):
        return self.prepared[self.group(index)][0]

    async def variant(self, index):
        turn = self.state["variants"][index]
        try:
            snapshot, steps = self.prepared[self.group(index)]
            turn["steps"] = list(steps)
            await generate(snapshot, self.choices[index], turn, self.notify)
        except Exception:
            turn.update(status="ошибка", preview="")
        self.notify()

    async def run(self, retry=None):
        try:
            if self.cases:
                await self.test()
            elif retry is not None:
                await self.variant(retry)
            else:
                for index, selection in enumerate(self.choices):
                    key = self.group(index)
                    if key in self.prepared:
                        continue
                    steps = []
                    if self.source and key == self.source_key:
                        snapshot = self.snapshot
                    else:
                        snapshot = await prepare(self.case, selection, steps, self.snapshot, day_part=self.day_part)
                    self.prepared[key] = snapshot, steps
                if not self.source:
                    self.snapshot = self.variant_snapshot(0)
                await asyncio.gather(*(self.variant(i) for i in range(len(self.choices))))
            self.state["status"] = "готово"
        except asyncio.CancelledError:
            self.state["status"] = "остановлено"
        except Exception:
            self.state["status"] = "ошибка подготовки"
        finally:
            if self.cases:
                self.save_report()
            self.notify()

    def retry(self, index):
        if self.vote is not None or self.cases or not self.task.done() or not self.snapshot:
            raise ValueError("Повтор сейчас недоступен.")
        if type(index) is not int or not 0 <= index < len(self.choices):
            raise ValueError("Вариант не найден.")
        self.state["variants"][index] = blank(self.choices[index][1], index)
        self.state["status"] = "выполняется"
        self.task = asyncio.create_task(self.run(index))

    def score(self, vote):
        if self.vote is not None or self.cases or not self.task.done() or len(self.choices) < 2:
            raise ValueError("Голосование недоступно.")
        if self.state["status"] != "готово" or any("answer" not in t for t in self.state["variants"]):
            raise ValueError("Сначала получите все ответы.")
        if vote not in ("tie", "bad") and (type(vote) is not int or not 0 <= vote < len(self.choices)):
            raise ValueError("Проверьте выбор.")
        self.studio.drafts.record("vote", {"winner": vote, "variants": [v for _, v in self.choices]})
        self.vote = self.state["vote"] = vote

    async def test(self):
        selection = self.choices[0]
        for case in self.cases:
            turn = blank(selection[1])
            row = {"case": case, "answer": "", "issues": [], "words": 0}
            try:
                snapshot = await prepare(case, selection, [], day_part=self.day_part)
                await generate(snapshot, selection, turn, lambda: None)
                row.update(turn["checks"], answer=turn["answer"])
                for word in case.get("avoid", "").splitlines():
                    if word.strip() and word.strip().casefold() in turn["answer"].casefold():
                        row["issues"].append("Нежелательная фраза — " + word)
            except LLMUnavailable as exc:
                row["issues"].append(exc.user_message)
                self.state["rows"].append(row)
                self.state["error"] = exc.user_message
                raise
            except Exception:
                row["issues"].append("Ошибка генерации или формата")
            self.state["rows"].append(row)
            self.notify()

    def save_report(self):
        rows = self.state["rows"]
        openings = Counter(" ".join(r["answer"].lower().split()[:3]) for r in rows if r["answer"])
        report = {**self.choices[0][1], "rows": rows, "total": len(self.cases), "status": self.state["status"],
                  "passed": sum(not r["issues"] for r in rows),
                  "repeated": sum(n - 1 for n in openings.values())}
        self.state["report"] = self.studio.drafts.record("report", report)


def scenario(payload):
    text = payload.get("input", "")
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("Введите текст до 4000 символов без команды. Для вопроса выберите режим /ask.")
    if text.strip().startswith("/"):
        raise ValueError("Введите текст без команды.")
    if payload.get("task") not in {"ask", "reaction"}:
        raise ValueError("Неизвестный режим.")
    return {**{k: str(payload.get(k, ""))[:4000] for k in ("group", "context", "expect", "avoid")},
            "input": text.strip(), "task": payload["task"]}
