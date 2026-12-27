"""Редакция «Лиза в яблоках» для обычного чата, редактора и лаборатории."""
from __future__ import annotations

import json
from pathlib import Path

from ..services import apples
from ..voice_config import SPEECH
from .chat import RETENTION_MS, now_ms
from .history import _pack, _unpack
from .settings import Drafts


class AppleDrafts(Drafts):
    edition_type = apples.AppleEdition
    baseline = staticmethod(apples.baseline)
    steps = {**apples.STEPS, "reaction": ("Разговор с Лизой", apples.DIALOGUE, apples.STEPS["reaction"][2])}
    labels = apples.LABELS

    def initialize(self):
        row = self.db.execute("SELECT id, data FROM versions ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            self.edition = self.edition_type.model_validate_json(row["data"])
            self.revision = row["id"]
            previous = json.loads(row["data"])
            current = self.data
            if "library" not in previous or "context_defaults" not in previous:
                self.commit(current, "Лиза в яблоках · Блоки и библиотека реплик")
            elif previous["prompts"].get(apples.POEM_FILE) != current["prompts"][apples.POEM_FILE]:
                self.commit(current, "Лиза в яблоках · Визуальная поэзия")
            elif "mood_tags" not in previous:
                # Проверки прежней версии относятся к автовыбору без тегов.
                self.commit(current, "Лиза в яблоках · Теги для автовыбора")
            elif apples.PLACE_FILE not in previous["prompts"]:
                self.commit(current, "Лиза в яблоках · Место")
            elif apples.DIALOGUE not in previous["prompts"]:
                self.commit(current, "Лиза в яблоках · Разговор с Лизой")
            elif previous["prompts"].get(apples.QUESTION_FILE) != current["prompts"][apples.QUESTION_FILE]:
                self.commit(current, "Лиза в яблоках · Вопрос Лизы")
            elif apples.THOUGHT_FILE not in previous["prompts"]:
                self.commit(current, "Лиза в яблоках · Мысль Лизы")
            elif not apples.GROUP_FILES.keys() <= previous["prompts"].keys():
                self.commit(current, "Лиза в яблоках · Публикации в беседах")
            elif any(previous["prompts"].get(p) != current["prompts"][p]
                     for p in (apples.DIALOGUE, apples.DIALOGUE_CHOOSER, apples.SAMPLES)):
                self.commit(current, "Лиза в яблоках · Короткие реплики в разговоре")
            elif any(previous.get(key, {}) != current[key] for key in ("prompts", "masks", "speech")):
                self.commit(current, "Лиза в яблоках · Дневник для себя")
        else:
            self.commit(self.project(), "Лиза в яблоках")

    def project(self):
        return apples.load_project(self.publication).model_dump()

    def publishable(self):
        return self.data

    def view(self):
        project = self.project()
        library = self.edition.library
        count = len(library.selected("diary", apples.BLOCKS))
        labels = {path: name for path, name in self.labels.items() if path in self.edition.prompts}
        labels[apples.EXAMPLES_FILE] = f"Эталонные реплики · {count}"
        shared = [path for path in labels if path in apples.SHARED or path in apples.MOOD_LABELS]
        fields = {k: v for k, v in SPEECH.items() if k not in self.edition.hidden_speech}
        from ..command_catalog import BY_MODE, COMMANDS
        groups = {"Разговор": ["reaction"], **{
            "/" + c.name: [m.key for m in c.modes] for c in COMMANDS if c.modes and "studio" in c.triggers
        }, "/send": [], "/pebble": []}
        related = {k: shared for k, steps in groups.items() if steps}
        related["/send"] = list(apples.GROUP_FILES)
        related["Разговор"] = [path for path in labels if path in {
            "core/lisa.md", apples.LANGUAGE_FILE, *apples.DIALOGUE_FILES, *apples.MOOD_FILES.values()
        } and path != apples.DIALOGUE]
        for mode in apples.DIALOGUE_MODES:
            name = "/" + BY_MODE[mode].name
            related[name] = [apples.DIALOGUE, apples.PLACE_FILE,
                             *(path for path in related["Разговор"] if path != apples.GREETING)]
        related["/liza"] = [apples.PLACE_FILE, *shared]
        related["/poem"] = [path for path in shared if path in apples.MOOD_LABELS
                            or path in {"core/lisa.md", apples.MASK_FILE}]
        for name, steps in groups.items():
            if steps:
                related[name] = list(dict.fromkeys([*related[name], *apples.FILES.values()]))
        versions = [dict(row) for row in self.db.execute(
            "SELECT id,name,comment,created FROM versions ORDER BY id DESC")]
        return {
            "revision": self.revision, "groups": groups,
            "shared": related,
            "chooser": apples.CHOOSER, "dialogueChooser": apples.DIALOGUE_CHOOSER,
            "contextSources": apples.SOURCES, "contextDefaults": self.edition.context_defaults, "blockLabels": apples.BLOCKS,
            "dispositions": {k: {
                "name": name, "path": apples.MOOD_FILES[k],
                "indices": [int(key[2:]) for key, _, _ in library.selected(k, apples.BLOCKS)
                            if key.startswith("d:") and key[2:].isdecimal()],
            } for k, (name, _, _) in self.edition.moods.items()},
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
    # Сохраняем базу авторизации и редакции после смены интерфейса.
    drafts = AppleDrafts(folder / "trials.json", publication or folder / "published" / "apples.json")
    return studio(key, drafts.path, wifi=wifi, history_path=history_path, drafts=drafts)
