"""Обновление базы бота сохраняет учёт и разделяет назначения по ботам."""

from types import SimpleNamespace

from bot import userctx
from bot.owner.access import Directory, Grant, allowed
from bot.owner.ledger import Ledger


def test_upgrade_and_restart_without_losing_stats(tmp_path, monkeypatch):
    monkeypatch.setattr(userctx, "VAULT_PATH", tmp_path)
    previous = Ledger(11, clock=lambda: 100)
    previous.event("old", "start")
    with previous.db() as db:
        db.executescript("DROP TABLE delegates; DROP TABLE nominations; DROP TABLE migrations;")

    current = Ledger(11, clock=lambda: 200)
    assert current.start == 100
    with current.db() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    directory = Directory(current)
    assert directory.change(Grant(77, "Редактор", "editor", {"-7": "*"}))
    assert not Directory(Ledger(12)).get(77)
    bot = SimpleNamespace(_apple_admin=SimpleNamespace(directory=Directory(Ledger(11))))
    assert allowed(bot, 77, "submit", -7)
    assert not allowed(bot, 77, "submit", -8)
    assert not allowed(bot, 77, "publish", -7)
    assert not allowed(bot, 77, "system")
    with current.db() as db:
        db.execute("DROP TABLE delegates")
    assert not allowed(bot, 77, "submit", -7)
