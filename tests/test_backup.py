from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from bot import backup


@pytest.mark.asyncio
async def test_concurrent_backup_freezes_files_and_sqlite(tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    import threading
    from contextlib import closing

    source = tmp_path / "vault"
    dest = tmp_path / "copies"
    source.mkdir()
    entered, release = threading.Event(), threading.Event()
    real = backup._publish
    calls = []

    def publish(*args):
        calls.append(True)
        entered.set()
        assert release.wait(5)
        return real(*args)

    def change(n):
        with closing(sqlite3.connect(source / "test.db")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER)")
            db.execute("INSERT INTO state VALUES (?)", (n,))
        (source / "counter").write_text(str(n))

    monkeypatch.setattr(backup, "_publish", publish)
    change(1)
    first = asyncio.create_task(backup.create_backup_async(source, dest))
    assert await asyncio.to_thread(entered.wait, 5)
    change(2)
    second = asyncio.create_task(backup.create_backup_async(source, dest))
    await asyncio.sleep(0)
    assert len(calls) == 1
    release.set()
    for n, result in enumerate(await asyncio.gather(first, second), 1):
        root = backup.restore_backup(result.path, tmp_path / f"restored-{n}")
        assert (root / "counter").read_text() == str(n)
        with closing(sqlite3.connect(root / "test.db")) as db:
            assert db.execute("SELECT max(id) FROM state").fetchone()[0] == n
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"



def test_backup_is_complete_excludes_git_and_rotates(tmp_path):
    source = tmp_path / "data"
    destination = tmp_path / "backups"
    (source / "users" / "42").mkdir(parents=True)
    (source / "users" / "42" / "about.md").write_text("Портрет\n", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "HEAD").write_text("old history", encoding="utf-8")
    (source / ".obsidian").mkdir()
    (source / ".obsidian" / "graph.json").write_text("local editor", encoding="utf-8")
    (source / "users" / "42" / "state.json.tmp").write_text("unfinished", encoding="utf-8")

    first = backup.create_backup(
        source, destination, keep=1, now=datetime(2026, 9, 19, tzinfo=timezone.utc)
    )
    assert first.files == 1
    assert backup.verify_backup(first.path)
    restored = backup.restore_backup(first.path, tmp_path / "restored")
    assert (restored / "users" / "42" / "about.md").read_text(encoding="utf-8") == "Портрет\n"
    with pytest.raises(ValueError):
        backup.restore_backup(first.path, restored)
    assert not (first.path / "data" / ".git").exists()
    assert not (first.path / "data" / ".obsidian").exists()
    assert not (first.path / "data" / "users" / "42" / "state.json.tmp").exists()
    assert backup.has_backup_this_week(
        destination, now=datetime(2026, 9, 19, tzinfo=timezone.utc)
    )

    second = backup.create_backup(
        source, destination, keep=1, now=datetime(2026, 9, 20, tzinfo=timezone.utc)
    )
    assert backup.verify_backup(second.path)
    assert not first.path.exists()
    (second.path / "data" / "users" / "42" / "about.md").write_text(
        "Повреждено\n", encoding="utf-8"
    )
    assert not backup.verify_backup(second.path)


def test_backup_rejects_nested_target(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    with pytest.raises(ValueError):
        backup.create_backup(source, source / "backups")


def test_week_boundary_uses_schedule_timezone(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    destination = tmp_path / "backups"
    backup.create_backup(
        source, destination, now=datetime(2026, 9, 20, 20, 0, tzinfo=timezone.utc)
    )
    assert backup.has_backup_this_week(
        destination, now=datetime(2026, 9, 20, 20, 30, tzinfo=timezone.utc)
    )
    assert not backup.has_backup_this_week(
        destination, now=datetime(2026, 9, 20, 21, 30, tzinfo=timezone.utc)
    )


def test_default_rotation_keeps_four_copies_of_each_user(tmp_path):
    source = tmp_path / "data"
    for uid in ("42", "77"):
        directory = source / "users" / uid
        directory.mkdir(parents=True)
        (directory / "about.md").write_text(uid, encoding="utf-8")
    destination = tmp_path / "backups"
    first = None
    for week in range(5):
        result = backup.create_backup(
            source,
            destination,
            now=datetime(2026, 9, 21, tzinfo=timezone.utc) + timedelta(weeks=week),
        )
        if first is None:
            first = result.path
    snapshots = backup._snapshots(destination)
    assert len(snapshots) == 4
    assert not first.exists()
    assert all(
        (snapshot / "data" / "users" / uid / "about.md").exists()
        for snapshot in snapshots
        for uid in ("42", "77")
    )


def test_startup_rotation_removes_excess_old_copies(tmp_path):
    source = tmp_path / "data"
    source.mkdir()
    destination = tmp_path / "backups"
    paths = [
        backup.create_backup(
            source,
            destination,
            keep=4,
            now=datetime(2026, 9, 21, tzinfo=timezone.utc) + timedelta(weeks=week),
        ).path
        for week in range(4)
    ]
    assert backup.prune_backups(destination, keep=3) == 1
    assert not paths[0].exists()
    assert len(backup._snapshots(destination)) == 3


@pytest.mark.parametrize("keep", [1, 4])
def test_invalid_snapshot_never_displaces_verified_copy(tmp_path, caplog, capsys, keep):
    source, copies = tmp_path / "data", tmp_path / "backups"
    source.mkdir()
    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    good = [backup.create_backup(source, copies, now=start + timedelta(days=i)).path
            for i in range(keep)]
    for date in ("20260925", "20261332"):
        bad = copies / f"backup-{date}T000000000000Z"
        bad.mkdir()
        (bad / "manifest.json").write_text("{}")
    assert backup.prune_backups(copies, keep=keep) == 0
    assert all(backup.verify_backup(path) for path in good)
    assert not backup.has_backup_this_week(copies, now=start + timedelta(days=24))
    assert backup.main(["latest", str(copies)]) == 0
    assert capsys.readouterr().out.strip() == good[-1].name
    assert "не прошёл проверку" in caplog.text
    assert bad.exists()


def test_mislabeled_or_damaged_snapshot_is_ignored_by_rotation(tmp_path):
    source, copies = tmp_path / "source", tmp_path / "copies"
    source.mkdir()
    (source / "log").write_text("data")
    valid, renamed, broken = [
        backup.create_backup(source, copies, now=datetime(2026, 9, day, tzinfo=timezone.utc)).path
        for day in (1, 2, 3)
    ]
    renamed.rename(copies / "backup-20260904T000000000000Z")
    (broken / "data/log").write_text("oops")
    assert backup.prune_backups(copies, keep=1) == 0
    assert backup.verify_backup(valid)
    assert backup.last_verified[copies] == datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp()


def test_failed_verification_before_publication_preserves_previous(tmp_path, monkeypatch):
    source, copies = tmp_path / "data", tmp_path / "backups"
    source.mkdir()
    first = backup.create_backup(source, copies, keep=1)
    verify = backup.verify_backup
    monkeypatch.setattr(backup, "verify_backup", lambda path: not path.name.endswith(".tmp") and verify(path))
    with pytest.raises(ValueError, match="verification"):
        backup.create_backup(source, copies, keep=1)
    assert list(copies.iterdir()) == [first.path]
    assert verify(first.path)
