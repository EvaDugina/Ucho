"""Редакция «Лиза в яблоках» для обычного чата, редактора и лаборатории."""
from __future__ import annotations

import json
from pathlib import Path

from ..services import apples, louvre
from ..voice_config import SPEECH
from .chat import RETENTION_MS, now_ms
from .history import _pack, _unpack
from .settings import Drafts


class AppleDrafts(Drafts):
    edition_type = apples.AppleEdition
    baseline = staticmethod(apples.baseline)
    steps = apples.STEPS
    labels = apples.LABELS

    def initialize(self):
        self.location = self.path.parent / "_louvre.json"
        row = self.db.execute("SELECT id, data FROM versions ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            self.edition = self.edition_type.model_validate_json(row["data"])
            self.revision = row["id"]
            previous = json.loads(row["data"])
            current = self.data
            if previous["prompts"].get(apples.POEM_FILE) != current["prompts"][apples.POEM_FILE]:
                self.commit(current, "Лиза в яблоках · Визуальная поэзия")
            elif "mood_tags" not in previous:
                # Проверки прежней версии относятся к автовыбору без тегов.
                self.commit(current, "Лиза в яблоках · Теги для автовыбора")
            elif any(previous.get(key, {}) != current[key] for key in ("prompts", "masks", "speech")):
                self.commit(current, "Лиза в яблоках · Дневник для себя")
        else:
            self.commit(self.project(), "Лиза в яблоках")

    def point(self):
        if self.location.exists():
            return louvre.Point.model_validate_json(self.location.read_bytes())
        return louvre.PETERSBURG

    def project(self):
        return apples.load_project(self.publication).model_dump()

    def publishable(self):
        return self.data

    def view(self):
        project = self.project()
        count = len(apples.reference_lines(self.edition.prompts[apples.EXAMPLES_FILE]))
        labels = {path: name for path, name in self.labels.items() if path in self.edition.prompts}
        labels[apples.EXAMPLES_FILE] = f"Эталонные реплики · {count}"
        shared = [path for path in labels if path in apples.SHARED or path in apples.MOOD_LABELS]
        fields = {k: v for k, v in SPEECH.items() if k not in self.edition.hidden_speech}
        groups = {"Запись": ["reaction"], **{f"/{cmd}": [mode] for cmd, mode in apples.COMMAND_MODES.items()},
                  "/mylouvre": [], "/pebble": []}
        related = {k: shared for k, steps in groups.items() if steps}
        related["/poem"] = [path for path in shared if path in apples.MOOD_LABELS
                            or path in {"core/lisa.md", apples.MASK_FILE}]
        versions = [dict(row) for row in self.db.execute(
            "SELECT id,name,comment,created FROM versions ORDER BY id DESC")]
        return {
            "revision": self.revision, "groups": groups,
            "shared": related,
            "chooser": apples.CHOOSER,
            "dispositions": {k: {"name": name, "path": apples.MOOD_FILES[k], "indices": ids}
                             for k, (name, _, ids) in self.edition.moods.items()},
            "steps": self.steps, "referenceCount": count, "base": {p: self.base[p] for p in labels},
            "labels": labels, "scales": apples.TRAITS, "fields": fields, "versions": versions,
            "manualReactions": [apples.MASK], "maskFacets": {}, "diaryFacets": {},
            "maskUsage": {apples.MASK: {task: self._mask_usage(apples.MASK, task) for task in self.steps}},
            "defaultMasks": self.baseline().model_dump()["masks"], "defaultSpeech": {}, "sources": {},
            "reactionDefaults": apples.OPTIONS.model_dump(), "published": project,
            "pending": project != self.publishable(), "hasPublication": self.publication.exists(),
            **self.data, "diff": self.diff(),
        }

    def import_trials(self, history):
        # Карточки короткоживущей версии студии доступны в обычной истории только для чтения.
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trials'").fetchone():
            return
        with self.db:
            self.db.execute("DELETE FROM trials WHERE created<=?", (now_ms() - RETENTION_MS,))
        with history.db:
            history.db.execute("CREATE TABLE IF NOT EXISTS imported_trials(id TEXT PRIMARY KEY)")
            for row in self.db.execute("SELECT id,created,card,trace,raw FROM trials"):
                if not history.db.execute("INSERT OR IGNORE INTO imported_trials VALUES(?)", (row["id"],)).rowcount:
                    continue
                card = _unpack(row["card"])
                text = card["input"] or ("/liza" if card["mode"] == "free" else "/telo")
                state = {"title": text[:48], "model": card["model"], "next": 3, "menus": {}, "renamed": False}
                uid = int(row["id"][:15], 16) or 1
                while history.db.execute("SELECT 1 FROM chats WHERE uid=?", (uid,)).fetchone():
                    uid += 1
                history.db.execute("INSERT INTO chats VALUES(?,?,?,?)", (uid, row["created"], _pack(state), row["raw"]))
                steps = [{"label": self.steps[card["mode"]][0], "task": card["mode"],
                          "status": "готово" if "result" in call else "ошибка",
                          "input": call["messages"][1:], "system": call["messages"][0]["content"],
                          "result": call.get("result", call.get("error")), "temperature": call["temperature"],
                          "model": call["model"], "provider": call["provider"], "ms": card["ms"]}
                         for call in _unpack(row["trace"])]
                turn = {"id": 1, "input": text, "model": card["model"], "voiceName": "Лиза в яблоках",
                        "revision": 1, "steps": steps, "preview": "", "status": "ошибка" if "error" in card else "готово",
                        "messages": [{"id": 2, "text": card.get("text") or card.get("error", "")}]}
                history.db.execute("INSERT INTO turns VALUES(?,?,?,NULL)", (uid, 1, _pack(turn)))


def create_app(key: str, folder: Path, *, wifi="", history_path=None, publication=None):
    from .server import create_app as studio

    folder.mkdir(parents=True, exist_ok=True)
    # Та же база авторизации и та же точка на карте после смены интерфейса.
    drafts = AppleDrafts(folder / "trials.json", publication or folder / "published" / "apples.json")
    return studio(key, drafts.path, wifi=wifi, history_path=history_path, drafts=drafts)
