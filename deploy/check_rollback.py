"""Проверка остановленного кандидата через read-only том. Без токена и импорта бота."""
import json
import os
from pathlib import Path


def check_state(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    for record in data["bots"].values():
        latest = record.get("latest", {})
        if (not isinstance(record["seen"], list) or record.get("backlog") or record.get("returns")
                or record.get("delayed_commands")
                or latest.get("status") in {"admitting", "running", "interrupted"}):
            raise ValueError("pending request")
        if "delivery" in latest:
            delivery = latest["delivery"]
            if delivery["status"] in {"declined", "confirmed_by_user"}:
                continue
            if (delivery["status"] != "sent" or not delivery.get("recorded")
                    or not delivery["ids"] or len(delivery["ids"]) != len(delivery["parts"])):
                raise ValueError("unresolved delivery")


def check(root):
    def failed(error):
        raise error

    if not root.is_dir() or root.is_symlink() or (root / ".ucho/restored").exists():
        raise ValueError("manual inspection required")
    for directory, folders, files in os.walk(root, onerror=failed):
        for name in folders + files:
            path = Path(directory) / name
            if path.is_symlink() or name.startswith("paused-"):
                raise ValueError("manual inspection required")
            if name == "_request.json":
                check_state(path)
            if name.startswith(("war-input-", "waiting-input-")) and name.endswith(".json"):
                if json.loads(path.read_text(encoding="utf-8")):
                    raise ValueError("unfinished command")


if __name__ == "__main__":
    check(Path("/vault"))
