"""Удалить прежнюю библиотеку при выпуске из рабочего тома Compose."""
import os
import re
import shutil
from pathlib import Path


def _mount_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value))


def remove_library(vault: Path, backups: Path, mountinfo: str) -> None:
    mounts = {}
    for line in mountinfo.splitlines():
        fields = line.split()
        mounts[_mount_path(fields[4])] = fields[2], _mount_path(fields[3])

    if vault not in mounts or backups not in mounts:
        raise ValueError("Не найдены отдельные тома дневника и резервных копий")
    vault_device, vault_root = mounts[vault]
    backup_device, backup_root = mounts[backups]
    if vault_device == backup_device and (
        vault_root.is_relative_to(backup_root) or backup_root.is_relative_to(vault_root)
    ):
        raise ValueError("Пути дневника и резервных копий пересекаются")

    library = vault / "books"
    if vault.is_symlink() or library.is_symlink() or any(path.is_relative_to(library) for path in mounts):
        raise ValueError("Недопустимая ссылка или вложенный том в каталоге библиотеки")
    if library.exists():
        if not library.is_dir() or not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError("Нельзя безопасно удалить каталог библиотеки")
        shutil.rmtree(library)


if __name__ == "__main__":
    vault = Path("/vault")
    if Path(os.environ.get("VAULT_PATH", "/vault")) != vault:
        raise SystemExit("Рабочий VAULT_PATH должен указывать на том /vault")
    remove_library(vault, Path("/backups"), Path("/proc/self/mountinfo").read_text())
