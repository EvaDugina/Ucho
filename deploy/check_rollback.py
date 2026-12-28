"""Выбор читателя остановленного хранилища. Только чтение, без рабочих секретов."""
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

RECOVERY_VERSION = "3"
LEGACY = "2"
OLD_MODES = {"reaction", "free", "weather", "poem", "question"}


def check_state(path, *, rollback=False):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("bots"), dict):
        raise ValueError("invalid journal")
    legacy = True
    for record in data["bots"].values():
        if not isinstance(record, dict) or not isinstance(record.get("latest", {}), dict):
            raise ValueError("invalid journal")
        latest = record.get("latest", {})
        if (not isinstance(record.get("seen"), list) or record.get("backlog") or record.get("returns")
                or record.get("delayed_commands")
                or latest.get("status") in {"admitting", "running", "interrupted"}):
            raise ValueError("pending request")
        if "delivery" in latest:
            delivery = latest["delivery"]
            if not isinstance(delivery, dict):
                raise ValueError("invalid delivery")
            if delivery.get("status") not in {"declined", "confirmed_by_user"} and (
                    delivery.get("status") != "sent" or not delivery.get("recorded")
                    or not delivery.get("ids") or len(delivery["ids"]) != len(delivery.get("parts", []))):
                raise ValueError("unresolved delivery")
    if not rollback:
        return legacy

    from bot import userctx
    from bot.repositories.request_state import validate_state, waiting_entries
    from bot.services.private_delivery import confirmed_prefix

    uid = int(path.parent.name)
    if uid <= 0 or path.parent != userctx.root_for(uid):
        raise ValueError("unexpected user path")
    with userctx.user_scope(uid):
        validate_state(data)
        for bot_id, record in data["bots"].items():
            latest = record["latest"]
            if not bot_id.isdecimal() or (latest and latest.get("status") != "completed"):
                raise ValueError("incomplete request")
            snapshot = latest.get("entry", {}).get("snapshot") or {}
            waiting = record.get("waiting")
            if waiting is not None and (not isinstance(waiting, (dict, list))
                                        or len(waiting_entries(record, uid)) !=
                                        (len(waiting) if isinstance(waiting, list) else 1)):
                raise ValueError("invalid waiting state")
            if (snapshot.get("mode", "reaction") not in OLD_MODES
                    or record.get("waiting") is not None or record.get("context_editor")
                    or set(record.get("source_overrides", {})) - OLD_MODES):
                legacy = False
            if "open_delivery" in record:
                # Только уже показанный выбор. На неизвестной фазе отправки
                # нельзя автоматически заново вызывать Telegram.
                legacy = False
                letter = record["open_delivery"]["delivery"]
                if (letter["status"] != "unknown" or not letter.get("prompt_token")
                        or not letter.get("prompt") or letter.get("question_retry_at")
                        or latest.get("delivery", {}).get("status") != "sent"):
                    raise ValueError("unresolved archived letter")
            for slot in (latest, record.get("open_delivery", {})):
                if "delivery" not in slot:
                    continue
                letter = slot["delivery"]
                if letter["metadata"]["mode"] not in OLD_MODES:
                    legacy = False
                ids, complete = confirmed_prefix(letter)
                if ids != letter["ids"] or complete != (letter["status"] == "sent"):
                    raise ValueError("unmatched history")
    return legacy


def check_database(path):
    # immutable допустим только без незавершённого журнала и после остановки записи.
    if not path.stat().st_size:
        raise ValueError("empty database")
    for suffix in ("-wal", "-journal"):
        other = Path(str(path) + suffix)
        if other.is_symlink() or (other.exists() and other.stat().st_size):
            raise ValueError("unfinished database write")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("broken database")
        if path.name.startswith("admin-"):
            if db.execute("PRAGMA user_version").fetchone()[0] > 1 or db.execute(
                "SELECT 1 FROM queue WHERE state IS NULL OR state NOT IN ('done','skipped') LIMIT 1"
            ).fetchone():
                raise ValueError("unresolved owner queue")


def check_quiet(root, *, rollback=False):
    """Общие ограничения снимка не зависят от особенностей старого читателя."""
    def failed(error):
        raise error

    legacy = True
    if not root.is_dir() or root.is_symlink() or (root / ".ucho/restored").exists():
        raise ValueError("manual inspection required")
    paths = []
    for directory, folders, files in os.walk(root, onerror=failed):
        file_names = set(files)
        for name in folders + files:
            path = Path(directory) / name
            if path.is_symlink() or name.startswith("paused-"):
                raise ValueError("manual inspection required")
            if name in file_names:
                if not path.is_file():
                    raise ValueError("unexpected file type")
                paths.append(path)
    for path in paths:
        name = path.name
        if name == "_request.json":
            if not check_state(path, rollback=rollback):
                legacy = False
        if name.startswith(("war-input-", "waiting-input-")) and name.endswith(".json"):
            if json.loads(path.read_text(encoding="utf-8")):
                raise ValueError("unfinished command")
        if not rollback:
            continue
        if name.startswith("news-pages-") and name.endswith(".json"):
            if json.loads(path.read_text(encoding="utf-8")):
                legacy = False
        if path.parent.name == "_publications" and name.endswith(".bin"):
            # Режим зашифрованного черновика неизвестен старому читателю.
            legacy = False
        if name.endswith(".sqlite3"):
            check_database(path)
        if name.endswith(".jsonl") and "00_raw" in path.parts:
            with path.open(encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("broken raw")
                    # После закрытия экрана /news запись по-прежнему можно
                    # процитировать в /send. У 0.3.0 нет её трёх представлений.
                    if event.get("kind") == "war":
                        war = event.get("metadata", {}).get("war", {})
                        if not isinstance(war, dict):
                            raise ValueError("invalid news entry")
                        if "line" in war:
                            legacy = False
    return legacy


def select(root, *, previous_version):
    if previous_version not in (LEGACY, RECOVERY_VERSION):
        raise ValueError("incompatible recovery version")
    compatible = check_quiet(root, rollback=True)
    return "reserve" if previous_version == LEGACY and not compatible else "previous"


def check(root, *, previous_version):
    if select(root, previous_version=previous_version) != "previous":
        raise ValueError("incompatible recovery state")


if __name__ == "__main__":
    # Вспомогательный контейнер получает только каталог данных. Импорты
    # валидаторов требуют настроек, но соединений с API здесь нет.
    os.environ.update(VAULT_PATH="/vault", OWNER_TELEGRAM_ID="1",
                      TELEGRAM_BOT_TOKEN="1:offline", AITUNNEL_API_KEY="offline")
    if len(sys.argv) != 3 or sys.argv[1] != "--select":
        raise SystemExit("explicit recovery selection required")
    try:
        print(select(Path("/vault"), previous_version=sys.argv[2]))
    except Exception:
        raise SystemExit("manual inspection required") from None
