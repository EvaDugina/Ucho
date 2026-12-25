"""Архив локальной студии. Временный дневник и снимки Arena принадлежат одному uid."""
from __future__ import annotations

import base64
import json
import shutil
import sqlite3
import zlib
from contextvars import copy_context
from pathlib import Path

from aiogram.types import Update

from .. import session, userctx
from ..services import apples
from .chat import RETENTION_MS, Chat, now_ms, variant_buttons
from .generation import Experiment


def _pack(value):
    return zlib.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(), 1)


def _unpack(data):
    return json.loads(zlib.decompress(data))


def _encode_files(files):
    return {str(path): base64.b64encode(data).decode("ascii") for path, data in files.items()}


def _decode_files(files):
    result = {}
    for name, data in files.items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("Неверный путь внутри снимка стенда.")
        result[path] = base64.b64decode(data, validate=True)
    return result


def _vault(uid):
    root = userctx.root_for(uid)
    files = {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
             if not p.is_symlink() and p.is_file() and p.suffix != ".tmp"}
    return _pack(_encode_files(files))


def _root(uid):
    root = userctx.root_for(uid)
    if uid <= 0 or root.is_symlink() or root.parent.is_symlink() or root.resolve() != (
        userctx.system_root().resolve() / "users" / str(uid)
    ):
        raise ValueError("Недопустимый каталог веб-чата.")
    return root


def _clear_runtime(uid):
    root = _root(uid)
    userctx.set_user(uid)
    session.clear()
    if root.exists():
        shutil.rmtree(root)


def _restore(uid, data):
    root = _root(uid)
    files = _decode_files(_unpack(data))
    for relative, content in files.items():
        target = root / relative
        if target.resolve() != root.resolve() / relative:
            raise ValueError("Ссылка внутри каталога веб-чата.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    session.restore_all(only_uid=uid)


def _metadata(chat):
    state = {"title": chat.title, "model": chat.model, "next": chat.next_id,
             "mode": chat.mode, "virtualTime": chat.virtual_time,
             "reactionMask": chat.reaction_mask, "diaryEnabled": chat.diary_enabled,
             "menus": chat.menus, "renamed": chat.renamed}
    if chat.last_failure:
        update, experiment = chat.last_failure
        state["retry"] = {
            "update": update.model_dump(mode="json", exclude_none=True),
            "prepared": experiment.retry_prepared, "mood": experiment.saved_mood,
            "mirror": experiment.mirror,
        }
    return _pack(state)


def _interrupt(turn):
    if turn["status"] != "выполняется":
        return
    turn["status"] = "прервано"
    if turn.get("preview"):
        turn["partial"], turn["preview"] = turn["preview"], ""
    for step in turn["steps"]:
        if step["status"] == "выполняется":
            step["status"] = "прервано"


class History:
    def __init__(self, path):
        self.folder = Path(path).parent
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS chats(
                uid INTEGER PRIMARY KEY, last_at INTEGER NOT NULL, state BLOB NOT NULL, vault BLOB);
            CREATE TABLE IF NOT EXISTS turns(
                uid INTEGER NOT NULL REFERENCES chats(uid) ON DELETE CASCADE,
                number INTEGER NOT NULL, data BLOB NOT NULL, replay BLOB,
                PRIMARY KEY(uid, number));
            CREATE TABLE IF NOT EXISTS lisa_pages(
                uid INTEGER NOT NULL REFERENCES chats(uid) ON DELETE CASCADE,
                last_turn INTEGER NOT NULL, page BLOB NOT NULL, trace BLOB NOT NULL,
                PRIMARY KEY(uid, last_turn));
        """)

    def pages(self, uid):
        return [_unpack(row[0]) for row in self.db.execute(
            "SELECT page FROM lisa_pages WHERE uid=? ORDER BY last_turn", (uid,))]

    def page_trace(self, uid, number):
        row = self.db.execute("SELECT trace FROM lisa_pages WHERE uid=? AND last_turn=?", (uid, number)).fetchone()
        if not row:
            raise ValueError("Страница не найдена.")
        return _unpack(row[0])

    def add_page(self, uid, page, trace):
        with self.db:
            self.db.execute("INSERT INTO lisa_pages VALUES(?,?,?,?)",
                            (uid, page["turn"], _pack(page), _pack(trace)))

    def save(self, chat, turns=(), *, checkpoint=False):
        # SSE-превью не пишутся по токенам. У каждой реплики свой снимок для повтора.
        with self.db:
            self.db.execute("""
                INSERT INTO chats(uid,last_at,state) VALUES(?,?,?)
                ON CONFLICT(uid) DO UPDATE SET last_at=excluded.last_at,state=excluded.state
            """, (chat.uid, chat.last_at, _metadata(chat)))
            for turn in turns:
                if turn["id"] in chat.replays and chat.replays[turn["id"]] is None:
                    self.db.execute("UPDATE turns SET data=? WHERE uid=? AND number=?",
                                    (_pack(turn), chat.uid, turn["id"]))
                    continue
                replay = chat.replays.get(turn["id"])
                blob = None
                if replay:
                    saved = {**replay, "files": _encode_files(replay["files"])}
                    if replay.get("before") is not None:
                        saved["before"] = _encode_files(replay["before"])
                    blob = _pack(saved)
                self.db.execute("INSERT OR REPLACE INTO turns VALUES(?,?,?,?)",
                                (chat.uid, turn["id"], _pack(turn), blob))
            if checkpoint:
                self.db.execute("UPDATE chats SET vault=? WHERE uid=?", (_vault(chat.uid), chat.uid))
        # В памяти достаточно индекса. Полная копия дневника нужна лишь при сравнении.
        for turn in turns:
            if turn["id"] in chat.replays:
                chat.replays[turn["id"]] = None

    def replay(self, uid, number):
        row = self.db.execute("SELECT replay FROM turns WHERE uid=? AND number=?", (uid, number)).fetchone()
        if not row or not row[0]:
            raise ValueError("Контекст сообщения уже недоступен.")
        snapshot = _unpack(row[0])
        snapshot["files"] = _decode_files(snapshot["files"])
        if snapshot.get("before") is not None:
            snapshot["before"] = _decode_files(snapshot["before"])
        return snapshot

    def load(self, drafts):
        for (uid,) in self.db.execute("SELECT uid FROM chats WHERE last_at<=?", (now_ms() - RETENTION_MS,)).fetchall():
            self.erase(uid, runtime=False)
        for uid, last_at, state, vault_data in self.db.execute("SELECT * FROM chats ORDER BY last_at"):
            _root(uid)
            state = _unpack(state)
            chat = copy_context().run(Chat, uid, state.get("mode", "owner"))
            chat.virtual_time = state.get("virtualTime")
            chat.title, chat.model = state["title"], state["model"]
            chat.reaction_mask = state.get("reactionMask")
            chat.diary_enabled = state.get("diaryEnabled", False)
            chat.last_at, chat.next_id, chat.renamed = last_at, state["next"], state["renamed"]
            chat.menus = {int(k): tuple(v) for k, v in state["menus"].items()}
            if vault_data:
                _restore(uid, vault_data)
            for number, data, replay in self.db.execute(
                "SELECT number,data,replay IS NOT NULL FROM turns WHERE uid=? ORDER BY number", (uid,)
            ):
                turn = _unpack(data)
                _interrupt(turn)
                chat.turns.append(turn)
                if "reactionMask" not in state and turn.get("task") == "reaction" and turn.get("mask"):
                    chat.reaction_mask = turn["mask"]
                if replay:
                    chat.replays[number] = None
            if isinstance(drafts.edition, apples.AppleEdition):
                chat.reaction_mask = apples.MASK
                chat.diary_enabled = False
                menus, chat.menus = chat.menus, {}
                for turn in chat.turns:
                    # Подпись берём по ключу из полного словаря. Запросы в инспекторе остаются подлинными.
                    if turn.get("disposition") in apples.MOODS:
                        turn["dispositionName"] = apples.MOODS[turn["disposition"]][0]
                    for message in turn["messages"]:
                        if (message["id"] in menus and message.get("contextMenu")
                                and any(b["value"].startswith("ctx:") for b in message.get("buttons", []))):
                            chat.menus[message["id"]] = menus[message["id"]]
                        elif (message["id"] in menus and turn.get("disposition") in apples.MOODS
                                and any(b.get("value") == apples.ANOTHER for b in message.get("buttons", []))):
                            chat.menus[message["id"]] = menus[message["id"]]
                            offer = any(b["value"] == "ctx:redo" for b in message["buttons"])
                            message["buttons"] = variant_buttons(drafts.edition, offer=offer)
                        else:
                            message.pop("buttons", None)
                    if turn.get("mask") != apples.MASK:
                        turn.pop("task", None)
                        turn.pop("retryable", None)
                        chat.replays.pop(turn["id"], None)
                if not chat.turns or chat.turns[-1].get("mask") != apples.MASK:
                    yield chat
                    continue
                callback = (state.get("retry") or {}).get("update", {}).get("callback_query")
                # Меню выбора уже закрыто. После ошибки модели повторяем сохранённый вход.
                context_retry = (callback and callback.get("data", "").startswith("ctx:")
                                 and "answerContext" in chat.turns[-1])
                if callback and not context_retry and (callback.get("data") not in apples.VARIANTS
                        or callback.get("message", {}).get("message_id") not in chat.menus):
                    chat.turns[-1].pop("retryable", None)
                    yield chat
                    continue
            if chat.reaction_mask and chat.reaction_mask not in drafts.edition.available():
                chat.reaction_mask = None
            if retry := state.get("retry"):
                turn = chat.turns[-1]
                if turn.get("mask") in {"contraband", "m_advocate"}:
                    turn.pop("retryable", None)
                    yield chat
                    continue
                update = Update.model_validate(retry["update"], context={"bot": chat.bot})
                # Том настроек могут восстановить отдельно от архива чатов.
                try:
                    settings = drafts.snapshot(turn["revision"])
                except ValueError:
                    turn.pop("retryable", None)
                    yield chat
                    continue
                old = Experiment(chat, turn, settings, turn["mask"],
                                 mirror=retry["mirror"])
                old.retry_prepared, old.saved_mood = retry["prepared"], retry["mood"]
                chat.last_failure = update, old
            yield chat

    def erase(self, uid, *, runtime=True):
        from .simulation import erase_group

        erase_group(self.folder, uid)
        with self.db:
            self.db.execute("DELETE FROM chats WHERE uid=?", (uid,))
        if runtime:
            copy_context().run(_clear_runtime, uid)
