"""Снимки файлового хранилища в отдельном каталоге хоста."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .atomic import atomic_write_json, atomic_write_text, sync_directory

_SNAPSHOT_NAME = re.compile(r"^backup-\d{8}T\d{12}Z$")
log = logging.getLogger(__name__)
last_verified: dict[Path, float] = {}
last_failed: dict[Path, float] = {}


@dataclass(frozen=True)
class BackupResult:
    path: Path
    files: int
    bytes: int


def _snapshots(destination: Path) -> list[Path]:
    return sorted(
        path
        for path in destination.iterdir()
        if path.is_dir()
        and not path.is_symlink()
        and _SNAPSHOT_NAME.fullmatch(path.name)
    )


def _verified(destination: Path, *, zone=None, week=None):
    """Повреждённые копии оставляем для диагностики вне лимита ротации."""
    for path in reversed(_snapshots(destination)):
        try:
            stamp = datetime.strptime(path.name, "backup-%Y%m%dT%H%M%S%fZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            log.warning("Некорректная дата снимка %s", path.name)
            continue
        if week is not None and stamp.astimezone(zone).isocalendar()[:2] != week:
            continue
        if verify_backup(path):
            folder = destination.resolve()
            last_verified[folder] = max(last_verified.get(folder, 0), stamp.timestamp())
            yield path
        else:
            log.warning("Снимок не прошёл проверку %s", path.name)


def has_backup_this_week(
    destination: Path,
    *,
    now: datetime | None = None,
    tz_name: str = "Europe/Moscow",
) -> bool:
    """Есть ли проверенный снимок за текущую календарную неделю зоны расписания."""
    if not destination.is_dir():
        return False
    zone = ZoneInfo(tz_name)
    week = (now or datetime.now(timezone.utc)).astimezone(zone).isocalendar()[:2]
    return next(_verified(destination, zone=zone, week=week), None) is not None


def prune_backups(destination: Path, *, keep: int = 4) -> int:
    """Удалить самые старые готовые снимки, сохраняя максимум четыре."""
    if not 1 <= keep <= 4:
        raise ValueError("BACKUP_KEEP must be between 1 and 4")
    # Полный обход должен отразить и удаление или повреждение прошлой копии.
    last_verified.pop(destination.resolve(), None)
    if not destination.is_dir():
        return 0
    root = destination.resolve(strict=True)
    old_paths = list(_verified(root))[keep:]
    for old in old_paths:
        if old.resolve(strict=False).parent != root:
            raise ValueError("unsafe backup retention path")
        shutil.rmtree(old)
    return len(old_paths)


def _fail_walk(error: OSError):
    raise error


def create_backup(source: Path, destination: Path, *, keep=4, now=None) -> BackupResult:
    """Синхронная команда для остановленного хранилища и локальных проверок."""
    return _publish(*_freeze(source, destination, keep, now), keep)


_copy_lock = asyncio.Lock()


async def create_backup_async(source, destination, *, keep=4, now=None, weekly=None):
    """Снимаем копию без переключения задач. Потоку доступна только копия."""
    async with _copy_lock:
        if weekly and await asyncio.to_thread(has_backup_this_week, destination, now=now, tz_name=weekly):
            return None
        frozen = _freeze(source, destination, keep, now)
        work = asyncio.create_task(asyncio.to_thread(_publish, *frozen, keep))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # Отмена вызывающего не останавливает поток. Не допускаем вторую ротацию.
            await work
            raise


def snapshot_entries(source: Path):
    """Единые правила обхода для создания снимка и последней сверки перед запуском."""
    for root, dirs, files in os.walk(source, onerror=_fail_walk, followlinks=False):
        current = Path(root)
        excluded_dirs = {".git", ".obsidian", ".ssh"}
        for name in dirs:
            if name not in excluded_dirs and (current / name).is_symlink():
                raise ValueError(f"symlink in backup source: {current / name}")
        dirs[:] = sorted(name for name in dirs if name not in excluded_dirs)
        relative_dir = current.relative_to(source)
        yield relative_dir, None
        for name in sorted(files):
            if (
                name.endswith(".tmp")
                or name == ".env"
                or name.startswith(".env.")
                or name.endswith((".pem", ".key", ".ppk"))
            ):
                continue
            original = current / name
            if original.is_symlink() or not original.is_file():
                raise ValueError(f"unsafe backup source file: {original}")
            yield original.relative_to(source), original


def _freeze(source, destination, keep, now):
    """Пока копируем изменяемые файлы и SQLite, цикл бота не меняет хранилище."""
    if not 1 <= keep <= 4:
        raise ValueError("BACKUP_KEEP must be between 1 and 4")
    if source.is_symlink():
        raise ValueError("backup source must not be a symlink")
    source = source.resolve(strict=True)
    destination = destination.resolve(strict=False)
    if not source.is_dir() or source.is_symlink():
        raise ValueError("backup source must be a regular directory")
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError("backup directory must be separate from data directory")
    destination.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ"
    )
    final = destination / f"backup-{stamp}"
    staging = destination / f".backup-{stamp}.tmp"
    staging.mkdir()
    data = staging / "data"
    data.mkdir()
    sizes = {}
    try:
        for relative, original in snapshot_entries(source):
            target = data / relative
            if original is None:
                target.mkdir(parents=True, exist_ok=True)
            else:
                sizes[relative] = original.stat().st_size
                shutil.copy2(original, target)
        return staging, final, stamp, sizes
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _publish(staging, final, stamp, sizes, keep):
    destination = final.parent
    data = staging / "data"
    manifest = {"created_at": stamp, "files": {}}
    count = total = 0
    try:
        for folder, _, names in os.walk(data, topdown=False, onerror=_fail_walk):
            for name in names:
                target = Path(folder) / name
                relative = target.relative_to(data)
                if target.is_symlink() or sizes.pop(relative, None) != target.stat().st_size:
                    raise ValueError("incomplete backup file")
                with target.open("rb+") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                    os.fsync(handle.fileno())
                size = target.stat().st_size
                manifest["files"][relative.as_posix()] = {"sha256": digest, "bytes": size}
                count += 1
                total += size
            sync_directory(Path(folder))
        if sizes:
            raise ValueError("missing backup files")
        manifest["file_count"] = count
        manifest["total_bytes"] = total
        atomic_write_json(staging / "manifest.json", manifest)
        if not verify_backup(staging):
            raise ValueError("backup verification failed")
        os.replace(staging, final)
        sync_directory(destination)
        last_verified[destination] = datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(
            tzinfo=timezone.utc).timestamp()
    except Exception:
        if staging.resolve(strict=False).parent == destination:
            shutil.rmtree(staging, ignore_errors=True)
        raise

    prune_backups(destination, keep=keep)
    return BackupResult(final, count, total)


def _matches_manifest(data: Path, manifest: dict) -> bool:
    files = manifest["files"]
    if not isinstance(manifest["created_at"], str) or not _SNAPSHOT_NAME.fullmatch("backup-" + manifest["created_at"]):
        return False
    datetime.strptime(manifest["created_at"], "%Y%m%dT%H%M%S%fZ")
    if type(manifest["file_count"]) is not int or type(manifest["total_bytes"]) is not int:
        return False
    if not isinstance(files, dict) or data.is_symlink() or not data.is_dir():
        return False
    seen = set()
    total_bytes = 0
    for item in data.rglob("*"):
        if item.is_symlink():
            return False
        if item.is_dir():
            continue
        name = item.relative_to(data).as_posix()
        if not item.is_file() or name not in files:
            return False
        expected = files[name]
        if type(expected["bytes"]) is not int or item.stat().st_size != expected["bytes"]:
            return False
        with item.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != expected["sha256"]:
                return False
        seen.add(name)
        total_bytes += expected["bytes"]
    return seen == set(files) and len(seen) == manifest["file_count"] and total_bytes == manifest["total_bytes"]


def verify_backup(path: Path) -> bool:
    """Проверить состав и хеши готового снимка перед восстановлением."""
    try:
        manifest_path = path / "manifest.json"
        if path.is_symlink() or manifest_path.is_symlink() or not manifest_path.is_file():
            return False
        manifest = json.loads(manifest_path.read_text("utf-8"))
        if _SNAPSHOT_NAME.fullmatch(path.name) and path.name != "backup-" + manifest["created_at"]:
            return False
        return _matches_manifest(path / "data", manifest)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def restore_backup(snapshot: Path, destination: Path) -> Path:
    """Восстановить проверенный снимок только в новый каталог."""
    if not verify_backup(snapshot):
        raise ValueError("backup verification failed")
    manifest = json.loads((snapshot / "manifest.json").read_text("utf-8"))
    snapshot = snapshot.resolve(strict=True)
    destination = destination.resolve(strict=False)
    if destination.exists() or snapshot == destination:
        raise ValueError("restore destination must not exist")
    if snapshot in destination.parents or destination in snapshot.parents:
        raise ValueError("restore destination must be separate from backup")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}-restore-{uuid.uuid4().hex}"
    try:
        shutil.copytree(snapshot / "data", staging, symlinks=True)
        if not _matches_manifest(staging, manifest):
            raise ValueError("restored files differ from backup")
        if any((staging / ".ucho").glob("admin-*.sqlite3")):
            atomic_write_text(staging / ".ucho" / "restored", uuid.uuid4().hex)
        os.rename(staging, destination)
    except Exception:
        if staging.exists() and staging.resolve(strict=False).parent == destination.parent:
            shutil.rmtree(staging)
        raise
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Создать, проверить или восстановить снимок")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("source", type=Path)
    create.add_argument("destination", type=Path)
    create.add_argument("--keep", type=int, default=4)
    latest = commands.add_parser("latest", help="Имя последнего готового снимка")
    latest.add_argument("directory", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("snapshot", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    if args.command == "latest":
        latest_valid = next(_verified(args.directory), None)
        if not latest_valid:
            parser.exit(1, "Готовых снимков нет\n")
        print(latest_valid.name)
        return 0
    if args.command == "create":
        result = create_backup(args.source, args.destination, keep=args.keep)
        print(f"{result.path} files={result.files} bytes={result.bytes}")
        return 0
    if args.command == "verify":
        ok = verify_backup(args.snapshot)
        print("OK" if ok else "FAILED")
        return 0 if ok else 1
    target = restore_backup(args.snapshot, args.destination)
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
