"""Репетиция на настоящей файловой системе контейнера с одноразовым vault."""
import json
import sqlite3
from contextlib import closing

import pytest
from test_admin_expansion import flush
from test_admin_expansion import rig as admin_rig

from bot import backup
from bot.groups.store import Store
from bot.owner.publications import Publications
from deploy import cutover

rig = admin_rig
ATTEMPT = "a" * 32


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "vault"
    copies = tmp_path / "copies"
    copies.mkdir()
    user = root / "users/42"
    raw = user / "00_raw/sessions"
    raw.mkdir(parents=True)
    (raw / "test.jsonl").write_text('{"text":"Последняя запись"}\n')
    (user / "_request.json").write_text(json.dumps({"bots": {"1": {"seen": ["msg"]}}}))
    return root, copies


def test_snapshot_is_immutable_and_no_rotation(source):
    root, copies = source
    results = [cutover.create(root, copies, str(i) * 32) for i in range(5)]
    with pytest.raises(FileExistsError):
        cutover.create(root, copies, "1" * 32)
    for i, (name, stamp, digest, count, size) in enumerate(results):
        snapshot = copies / (str(i) * 32) / name
        assert cutover.prove(root, snapshot, stamp) == (digest, count, size)
        assert count == 2 and size > 0 and list(snapshot.parent.iterdir()) == [snapshot]
        assert "Последняя запись" in (snapshot / "data/users/42/00_raw/sessions/test.jsonl").read_text()


@pytest.mark.parametrize("change", ["add", "overwrite", "remove", "restore", "snapshot", "manifest"])
def test_recheck_after_operator_confirmation(source, change):
    root, copies = source
    name, stamp, *_ = cutover.create(root, copies, ATTEMPT)
    snapshot = copies / ATTEMPT / name
    record = root / "users/42/_request.json"
    if change == "add":
        (root / "new").touch()
    elif change == "remove":
        record.unlink()
    elif change == "snapshot":
        (snapshot / "data/users/42/_request.json").write_text("other")
    elif change == "manifest":
        (snapshot / "manifest.json").write_text("{}")
    else:
        old = record.read_bytes()
        record.write_bytes(b"x" * len(old))
        if change == "restore":
            record.unlink()
            record.write_bytes(old)
    with pytest.raises(ValueError):
        cutover.prove(root, snapshot, stamp)


@pytest.mark.parametrize("stage", ["create_backup", "verify_backup", "restore_backup", "full"])
def test_cannot_approve_after_copy_error(source, stage, monkeypatch):
    root, copies = source
    original = cutover.fingerprint(root)

    def failure(*args, **kwargs):
        raise OSError("I/O")

    if stage == "full":
        from types import SimpleNamespace

        monkeypatch.setattr(cutover.shutil, "disk_usage", lambda folder: SimpleNamespace(free=0))
    elif stage == "verify_backup":
        monkeypatch.setattr(backup, stage, lambda path: False)
    else:
        monkeypatch.setattr(backup, stage, failure)
    with pytest.raises((OSError, ValueError)):
        cutover.create(root, copies, ATTEMPT)
    assert cutover.fingerprint(root) == original


@pytest.mark.parametrize("fault", ["unknown", "waiting", "sending", "failed", "bad-db", "raw",
                                   "pending", "restored", "symlink"])
def test_unresolved_or_broken_data(source, fault):
    root, copies = source
    (root / ".ucho").mkdir()
    path = root / ".ucho/admin-1.sqlite3"
    if fault == "bad-db":
        path.write_bytes(b"corrupt")
    elif fault == "raw":
        (root / "users/42/00_raw/sessions/test.jsonl").write_text("{")
    elif fault == "pending":
        (root / "users/42/_request.json").write_text('{"bots":{"1":{"seen":[],"backlog":{"id":1}}}}')
    elif fault == "restored":
        (root / ".ucho/restored").write_text("marker")
    elif fault == "symlink":
        (root / "link").symlink_to(copies)
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE queue (state TEXT)")
            db.execute("INSERT INTO queue VALUES (?)", (fault,))
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        cutover.create(root, copies, ATTEMPT)


@pytest.mark.asyncio
async def test_t0_t1_revocation_and_recorded_delivery(rig, tmp_path):
    await rig.active()
    await rig.agree()
    await flush(rig)
    book = Publications(rig.store)
    item = book.create([rig.room])
    item.text = "Сохранённый черновик"
    book.save(item)
    source = tmp_path / "vault"
    copies = tmp_path / "copies"
    copies.mkdir()
    user = source / "users/42"
    user.mkdir(parents=True, exist_ok=True)
    record = user / "_request.json"
    record.write_text('{"bots":{"1":{"seen":[]}}}')
    name, stamp, *_ = cutover.create(source, copies, ATTEMPT)
    t0 = copies / ATTEMPT / name
    old = backup.restore_backup(t0, tmp_path / "t0")
    keys = tmp_path / "keys"
    assert (old / ".ucho/restored").is_file()
    assert not list(old.rglob("*.key"))
    assert Publications(Store(1, root=old, keys=keys)).items[item.id].text == item.text
    assert Publications(Store(1, root=old, keys=tmp_path / "missing")).unavailable == 1

    # После старта кандидат зафиксировал отправку. Участник отозвал согласие.
    rig.store.revoke(rig.room, 2)
    delivery = dict(status="sent", ids=[765], parts=["Ответ"], recorded=True)
    record.write_text(json.dumps({"bots": {"1": {"seen": ["77"], "latest": {"delivery": delivery}}}}))
    with pytest.raises(ValueError):
        cutover.prove(source, t0, stamp)
    name, *_ = cutover.create(source, copies, "b" * 32)
    after = backup.restore_backup(copies / ("b" * 32) / name, tmp_path / "t1")
    for path in (old, after):
        store = Store(1, root=path, keys=keys)
        assert "2" not in store.load(rig.room.chat).grants
    assert json.loads((after / "users/42/_request.json").read_text())["bots"]["1"]["latest"]["delivery"] == delivery
    assert backup.verify_backup(t0)
