"""Снимки, публикации и локальные записи студии."""
from __future__ import annotations

import difflib
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from .. import game_traits
from ..atomic import atomic_write_json
from ..services import apples
from ..voice_config import (
    EXTRA_FILES,
    GROUPS,
    MANUAL_REACTIONS,
    PROMPTS,
    PUBLICATION,
    RETIRED_STEPS,
    SPEECH,
    STEPS,
    TRAITS,
    Edition,
    ReactionOptions,
    baseline,
    load_project,
)
from .presets import defaults, transfer

MODELS = {
    "google/gemini-3.8-flash": "Gemini 3.8 Flash",
    "z-ai/glm-5.3-flash": "glm-5.3-flash",
    "deepseek/deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
}
DEFAULT_MODEL = next(iter(MODELS))


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def compare(left, right):
    def lines(obj):
        if "mood_tags" in obj:
            # У списка на нескольких строках имя маски часто остаётся за границей отличий.
            obj = {**obj, "mood_tags": {
                apples.MOODS[k][0]: ", ".join(tags) for k, tags in obj["mood_tags"].items()
            }}
        return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False).splitlines()
    return "\n".join(difflib.unified_diff(lines(left), lines(right), "было", "стало", lineterm=""))


def set_prompt(data, name, text):
    if not isinstance(name, str) or name not in data["prompts"]:
        raise ValueError("Выберите промпт из каталога.")
    if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
        raise ValueError("Введите текст промпта длиной до 100 000 символов.")
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
    data["prompts"][name] = text
    for key in data["masks"]:
        if name == f"masks/lisa-{key}.md":
            data["masks"][key]["text"] = text


class Drafts:
    edition_type = Edition
    baseline = staticmethod(baseline)
    steps = STEPS
    labels = PROMPTS

    def __init__(self, path: Path, publication=None):
        self.path = path
        self.publication = publication or path.parent / "published" / PUBLICATION.name
        self.base = self.baseline().prompts
        self.db = sqlite3.connect(path.with_suffix(".sqlite3"))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS versions (
          id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
          name TEXT, comment TEXT, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS records (
          id INTEGER PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
        self.initialize()

    def initialize(self):
        path = self.path
        row = self.db.execute("SELECT * FROM versions ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            self.edition = Edition.model_validate_json(row["data"])
            self.revision = row["id"]
            if {"contraband", "m_advocate"} & json.loads(row["data"])["masks"].keys():
                self.commit(self.data, "Сняты Контрабанда и Заступница")
        else:
            data = self.project()
            if path.exists():
                old = json.loads(path.read_text("utf-8"))
                for key, text in old["prompts"].items():
                    if key not in RETIRED_STEPS.values() and key != "masks/lisa-contraband.md":
                        set_prompt(data, key, text)
                data["temperatures"].update(old["temperatures"])
            self.commit(data, "Исходная версия")
        # Маркер и снимок фиксируются вместе. Восстановление v1 остаётся явным выбором.
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            data = self.data
            if version == 0:
                transfer(data)
            mask = data["masks"]["untouchable"]
            if not mask["facets"]:
                mask["facets"] = game_traits.defaults(game_traits.MASKS["untouchable"])
            name = "Исходный характер Лизы" if version == 0 else "Неприкосновенна · пять черт характера"
            self.commit(data, name, migration=True)

    @property
    def data(self):
        return self.edition.model_dump()

    def project(self):
        return load_project(self.publication).model_dump(exclude={"reaction_options", "lisa_diary"})

    def publishable(self):
        return self.edition.model_dump(exclude={"reaction_options", "lisa_diary"})

    def snapshot(self, revision=None):
        if revision is None or revision == self.revision:
            return SimpleNamespace(edition=self.edition, revision=self.revision)
        row = self.db.execute("SELECT data FROM versions WHERE id=?", (revision,)).fetchone()
        if not row:
            raise ValueError("Версия не найдена.")
        edition = self.edition_type.model_validate_json(row[0], context={"historical": True})
        return SimpleNamespace(edition=edition, revision=int(revision))

    def commit(self, data, name="", comment="", *, migration=False):
        edition = self.edition_type.model_validate(data)
        raw = edition.model_dump_json()
        if len(raw.encode()) > 3_000_000:
            raise ValueError("Размер версии больше 3 МБ.")
        with self.db:
            row = self.db.execute("INSERT INTO versions(name,comment,data) VALUES(?,?,?)",
                                  (str(name)[:100], str(comment)[:1000], raw))
            if migration:
                self.db.execute("PRAGMA user_version = 2")
        self.revision, self.edition = row.lastrowid, edition

    def diff(self, only=None):
        parts = []
        for name, draft in sorted(self.edition.prompts.items()):
            if only is None or name == only:
                parts.extend(difflib.unified_diff(
                    self.base[name].splitlines(True), draft.splitlines(True),
                    fromfile=f"a/prompts/{name}", tofile=f"b/prompts/{name}",
                ))
        return "".join(parts)

    def prompt_history(self, name):
        versions = []
        step = next((k for k, (_, path, _) in self.steps.items() if path == name), None)
        added = {*apples.FILES.values(), apples.QUESTION_FILE, apples.THOUGHT_FILE,
                 *apples.DIALOGUE_FILES, *apples.GROUP_FILES}
        previous = None
        for row in self.db.execute("SELECT * FROM versions ORDER BY id"):
            # Миграция подставляет новое поле только при открытии, его истории ещё не было.
            if name in added and name not in json.loads(row["data"])["prompts"]:
                continue
            data = self.edition_type.model_validate_json(row["data"], context={"historical": True}).model_dump()
            if name not in data["prompts"]:
                continue
            content = (data["prompts"][name], data["temperatures"].get(step))
            if content != previous:
                versions.append({"id": row["id"], "name": row["name"], "created": row["created"],
                                 "text": content[0], "temperature": content[1]})
            previous = content
        return list(reversed(versions))

    def _mask_usage(self, key, task):
        # Справка показывает источник действующих значений без копирования текстов и примеров.
        edition = self.edition
        local = edition.speech_overrides(task, key)
        if isinstance(edition, apples.AppleEdition):
            rules = edition.speech_rules(task, key, dialogue=task == "reaction")
        else:
            rules = edition.speech_rules(task, key)
        return {
            "temperature": edition.temperature(task, key, self.steps[task][2]),
            "speech": {k: "mask" if k in local else "common" for k in rules},
        }

    def view(self):
        project = self.project()
        initial = defaults()
        versions = [dict(row) for row in self.db.execute(
            "SELECT id,name,comment,created FROM versions ORDER BY id DESC")]
        return {
            "revision": self.revision, "groups": GROUPS, "shared": EXTRA_FILES,
            "steps": STEPS, "labels": PROMPTS, "base": self.base,
            "scales": TRAITS, "fields": SPEECH, "versions": versions,
            "manualReactions": list(MANUAL_REACTIONS),
            "maskFacets": game_traits.MASKS, "diaryFacets": game_traits.DIARY,
            "maskUsage": {key: {task: self._mask_usage(key, task) for task in ("reaction", "ask")
                                if task == "reaction" or key not in MANUAL_REACTIONS}
                          for key in self.edition.available()},
            "defaultMasks": initial["masks"], "defaultSpeech": initial["speech"], "sources": initial["sources"],
            "reactionDefaults": ReactionOptions().model_dump(),
            "published": project, "pending": project != self.publishable(),
            "hasPublication": self.publication.exists(),
            **self.data, "diff": self.diff(),
        }

    def save(self, data):
        if "edition" in data:
            self.commit(data["edition"], data.get("name", ""), data.get("comment", ""))
            return
        new = self.data
        name = data.get("path")
        set_prompt(new, name, data.get("text"))
        step = next((key for key, (_, path, _) in self.steps.items() if path == name), None)
        if step:
            temp = data.get("temperature")
            if type(temp) not in (int, float) or not 0 <= temp <= 2:
                raise ValueError("Температура должна быть числом от 0 до 2.")
            new["temperatures"].pop(step, None)
            if temp != self.steps[step][2]:
                new["temperatures"][step] = temp
        self.commit(new, self.labels[name])

    def preview(self):
        project = self.project()
        report = next((r for r in self.records("report") if r["revision"] == self.revision), None)
        edition = self.publishable()
        return {"diff": compare(project, edition), "edition": edition, "report": report,
                "token": digest([self.revision, self.data, project])}

    def publish(self, token):
        if not token or token != self.preview()["token"]:
            raise ValueError("Версия изменилась. Обновите предпросмотр публикации.")
        atomic_write_json(self.publication, self.publishable())

    def records(self, kind):
        return [dict(json.loads(row["data"]), id=row["id"], created=row["created"]) for row in
                self.db.execute("SELECT * FROM records WHERE kind=? ORDER BY id DESC", (kind,))]

    def record(self, kind, data, row_id=None):
        raw = json.dumps(data, ensure_ascii=False)
        with self.db:
            if row_id is None:
                return self.db.execute("INSERT INTO records(kind,data) VALUES(?,?)", (kind, raw)).lastrowid
            changed = self.db.execute("UPDATE records SET data=? WHERE kind=? AND id=?", (raw, kind, row_id))
            if not changed.rowcount:
                raise ValueError("Запись не найдена.")
            return row_id
