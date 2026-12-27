"""Финальный снимок остановленного бота. Без Telegram, рабочих ключей и сети."""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from bot import backup
from deploy.check_rollback import check_quiet

ATTEMPT = re.compile(r"[0-9a-f]{32}")
SNAPSHOT = re.compile(r"backup-\d{8}T\d{12}Z")
ROOT = Path("/vault")
COPIES = Path("/cutover")


def fingerprint(root, manifest=None):
    """ctime замечает даже запись с возвратом старого содержимого. atime не учитываем."""
    digest = hashlib.sha256()
    remaining = dict(manifest["files"]) if manifest is not None else {}
    for relative, file in backup.snapshot_entries(root):
        path = root / relative
        info = path.stat()
        name = relative.as_posix()
        stamp = (name, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size, info.st_mode)
        digest.update(json.dumps(stamp, ensure_ascii=True).encode("ascii"))
        if file is not None and manifest is not None:
            expected = remaining.pop(name, None)
            if not expected or info.st_size != expected["bytes"]:
                raise ValueError("source file set changed")
            with file.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected["sha256"]:
                    raise ValueError("source contents changed")
    if remaining:
        raise ValueError("missing source file")
    return digest.hexdigest()


def inspect_restored(root):
    # SQLite может обновлять служебные файлы. Открываем только пробное восстановление.
    for path in root.rglob("*.sqlite3"):
        if path.stat().st_size == 0:
            raise ValueError("empty database")
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("invalid database")
            if path.parent == root / ".ucho" and path.name.startswith("admin-"):
                if db.execute(
                    "SELECT 1 FROM queue WHERE state IS NULL OR state NOT IN ('done','skipped') LIMIT 1"
                ).fetchone():
                    raise ValueError("unresolved owner queue")
    for path in root.glob("users/*/00_raw/sessions/**/*.jsonl"):
        with path.open(encoding="utf-8") as records:
            for line in records:
                if not isinstance(json.loads(line), dict):
                    raise ValueError("invalid session record")


def prove(root, snapshot, stamp):
    if snapshot.is_symlink() or not backup.verify_backup(snapshot):
        raise ValueError("invalid snapshot")
    raw = (snapshot / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    if fingerprint(root, manifest) != stamp or fingerprint(root) != stamp:
        raise ValueError("source changed")
    return hashlib.sha256(raw).hexdigest(), manifest["file_count"], manifest["total_bytes"]


def create(root, copies, attempt):
    if not ATTEMPT.fullmatch(attempt) or copies.is_symlink() or root.is_symlink():
        raise ValueError("invalid cutover paths")
    destination = copies / attempt
    destination.mkdir(mode=0o700)  # Никогда не дополнять и не ротировать чужую попытку.
    stamp = fingerprint(root)
    check_quiet(root)
    size = sum(item.stat().st_size for _, item in backup.snapshot_entries(root) if item)
    if shutil.disk_usage(destination).free < 2 * size:
        raise OSError("not enough space for rehearsal")
    snapshot = backup.create_backup(root, destination).path
    if not backup.verify_backup(snapshot):
        raise ValueError("verification failed")
    with tempfile.TemporaryDirectory(dir=destination, prefix=".rehearsal-") as temporary:
        restored = backup.restore_backup(snapshot, Path(temporary) / "vault")
        inspect_restored(restored)
    return snapshot.name, stamp, *prove(root, snapshot, stamp)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("attempt")
    parser.add_argument("--confirm", nargs=3, metavar=("SNAPSHOT", "STAMP", "MANIFEST"))
    args = parser.parse_args()
    if not ATTEMPT.fullmatch(args.attempt):
        parser.error("invalid attempt")
    os.umask(0o077)
    if args.confirm:
        name, stamp, digest = args.confirm
        folder = COPIES / args.attempt
        if not SNAPSHOT.fullmatch(name) or folder.is_symlink():
            parser.error("invalid snapshot path")
        if prove(ROOT, folder / name, stamp)[0] != digest:
            raise ValueError("manifest changed")
        print("OK")
    else:
        print(*create(ROOT, COPIES, args.attempt))


if __name__ == "__main__":
    main()
