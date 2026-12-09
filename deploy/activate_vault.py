"""Переключить локальный vault на проверенный снимок, сохранив прежнюю копию."""
import argparse
import json
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from bot.backup import restore_backup


@contextmanager
def _lock(target: Path):
    import fcntl  # Команда запускается в Linux-контейнере на локальной машине.

    with (target.parent / f".{target.name}.sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def activate(snapshot: Path, target: Path) -> Path | None:
    if not target.is_absolute() or target == target.parent or target.resolve() != target:
        raise ValueError("Ожидается абсолютный путь локальной папки без ссылок")
    source = snapshot.resolve(strict=True)
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Хранилище снимков должно быть отдельно от локального vault")
    target.parent.mkdir(parents=True, exist_ok=True)
    with _lock(target):
        if target.exists() and not target.is_dir():
            raise ValueError("Путь локального vault занят файлом")
        tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
        prepared = target.with_name(f".{target.name}.incoming-{tag}")
        previous = target.with_name(f"{target.name}.before-{tag}") if target.exists() else None
        restore_backup(snapshot, prepared)
        try:
            settings = target / ".obsidian"
            if (prepared / ".obsidian").exists():
                raise ValueError("Серверный снимок содержит локальные настройки Obsidian")
            if settings.is_symlink():
                raise ValueError("Локальная .obsidian является ссылкой")
            if settings.exists():
                shutil.copytree(settings, prepared / ".obsidian", symlinks=True)
                if any(p.is_symlink() for p in (prepared / ".obsidian").rglob("*")):
                    raise ValueError("Ссылка в настройках Obsidian")
            if previous:
                target.rename(previous)
            try:
                prepared.rename(target)
            except OSError:
                if previous:
                    previous.rename(target)
                raise
        finally:
            if prepared.exists():
                shutil.rmtree(prepared)
    return previous


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    previous = activate(args.snapshot, args.target)
    manifest = json.loads((args.snapshot / "manifest.json").read_text("utf-8"))
    print(f"Снимок {manifest['created_at']}, проверено файлов: {len(manifest['files'])}")
    print(f"Vault: {args.target}")
    if previous:
        print(f"Прежний vault: {previous}")
