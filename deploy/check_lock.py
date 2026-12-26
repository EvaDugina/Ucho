"""Сравнить полный состав приложения с зафиксированными дистрибутивами."""
import re
from importlib.metadata import distributions
from pathlib import Path


def key(name):
    return re.sub("[-_.]+", "-", name).lower()


def verify():
    expected = {}
    for line in Path("requirements-lock.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            package, version = line.split("==")
            expected[key(package)] = version
    actual = {key(dist.name): dist.version for dist in distributions() if key(dist.name) != "pip"}
    if expected != actual:
        diff = sorted(k for k in set(expected) | set(actual) if expected.get(k) != actual.get(k))
        raise SystemExit(f"Расхождение зависимостей {diff}")
    print(f"Сверено пакетов {len(expected)}")


if __name__ == "__main__":
    verify()
