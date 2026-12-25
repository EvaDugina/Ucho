"""Точный индекс обработанных ID. Соединение закрывается до следующего снимка."""
import sqlite3
from contextlib import closing
from pathlib import Path


class IdIndex:
    def __init__(self, path: Path):
        self.path = path

    def _open(self, mode):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("Недопустимый путь индекса")
        return sqlite3.connect(self.path.absolute().as_uri() + "?mode=" + mode, uri=True)

    def add(self, values):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self._open("rwc")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS ids (value BLOB PRIMARY KEY) WITHOUT ROWID")
            db.executemany("INSERT OR IGNORE INTO ids VALUES (?)", ((value,) for value in values))

    def contains(self, value):
        # Отсутствующий или повреждённый индекс не даёт повторить старое действие.
        with closing(self._open("ro")) as db:
            return db.execute("SELECT 1 FROM ids WHERE value=?", (value,)).fetchone() is not None
