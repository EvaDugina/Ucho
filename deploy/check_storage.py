"""Проверка доступа от имени кандидата без открытия файлов и изменения томов."""
import os
from pathlib import Path


def check(root):
    def fail(error):
        raise error

    if not root.is_dir() or root.is_symlink():
        raise PermissionError(f"Недоступный том {root}")
    for directory, _, files in os.walk(root, onerror=fail):
        if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
            raise PermissionError(f"Нет доступа к каталогу в {root}")
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink() and not os.access(path, os.R_OK | (0 if root.name == "backups" else os.W_OK)):
                raise PermissionError(f"Нет доступа к файлу в {root}")


if __name__ == "__main__":
    if (os.getuid(), os.getgid()) != (10001, 10001):
        raise SystemExit("Неожиданный UID/GID")
    for folder in ("/vault", "/backups", "/group-keys", "/app/.logs"):
        check(Path(folder))
