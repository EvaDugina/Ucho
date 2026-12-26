"""Find and read a speech-variants JSON snapshot, without a browser."""
import argparse
import json
import re
import sys
from pathlib import Path


def material(path):
    text = path.read_text(encoding="utf-8-sig")
    match = re.search(r'<script type="application/json" id="material">(.*?)</script>', text, re.S)
    if not match:
        raise ValueError("В HTML не найдена подборка speech-variants")
    return json.loads(match[1])


def read_result(path, book):
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    if (doc.get("format"), doc.get("id")) != ("speech-variants-v1", book["id"]):
        raise ValueError("Файл относится к другой подборке")
    # A matching id alone cannot identify an edition whose text has been replaced.
    def index(data, key):
        rows = [(s["id"], s["title"], v["id"], v[key]) for s in data["scenes"] for v in s["variants"]]
        if not rows:
            raise ValueError("Нет исходных реплик")
        return sorted(rows)
    if index(book, "text") != index(doc, "original"):
        raise ValueError("Исходные реплики отличаются от этой редакции HTML")
    for scene in doc["scenes"]:
        if not isinstance(scene.get("note", ""), str):
            raise ValueError("Некорректная заметка")
        for v in scene["variants"]:
            if not isinstance(v["selected"], bool) or not isinstance(v["current"], str):
                raise ValueError("Некорректная отметка или редакция")
            if v.get("draft") is not None and not isinstance(v["draft"], str):
                raise ValueError("Некорректный черновик")
    return doc


def locate(html, book, dirs, explicit):
    if explicit:
        return explicit, read_result(explicit, book), []
    prefix = re.escape(book["id"])
    pattern = re.compile(prefix + r"-choice(?:-live)?(?:\s*\(\d+\))?\.json", re.I)
    locations = [html.parent, *dirs, *(Path.home() / name for name in ("Downloads", "Documents", "Desktop"))]
    candidates = {}
    warnings = []
    for folder in dict.fromkeys(locations):
        try:
            for item in folder.iterdir():
                if pattern.fullmatch(item.name) and item.is_file() and not item.is_symlink():
                    candidates[item.resolve()] = item.stat().st_mtime_ns
        except FileNotFoundError:
            continue
        except OSError as e:
            warnings.append(str(e))
    valid = []
    for path in sorted(candidates, key=lambda p: (-candidates[p], str(p))):
        try:
            result = read_result(path, book)
            valid.append((path, result))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            warnings.append(f"{path.name} — {e}")
    if not valid:
        detail = "\n".join(warnings)
        raise ValueError(f"Нет подходящей копии для {book['id']}. Свяжите файл в HTML или укажите --file. {detail}")
    if len(valid) > 1:
        warnings.append("По времени изменения выбран последний подходящий файл. Другие копии — "
                        + ", ".join(str(p) for p, _ in valid[1:]))
    return valid[0][0], valid[0][1], warnings


def report(doc, full):
    counts = {"selected": 0, "edited": 0, "drafts": 0, "notes": 0, "scenes_with_selection": 0}
    scenes = []
    for scene in doc["scenes"]:
        note = scene.get("note", "")
        counts["notes"] += bool(note.strip())
        rows = []
        counts["scenes_with_selection"] += any(v["selected"] for v in scene["variants"])
        for v in scene["variants"]:
            edited = v["original"] != v["current"]
            draft = v.get("draft") is not None and v["draft"] != v["current"]
            counts["selected"] += v["selected"]
            counts["edited"] += edited
            counts["drafts"] += draft
            if full or v["selected"] or edited or draft:
                rows.append({**v, "edited": edited})
        if full or rows or note.strip():
            scenes.append({**scene, "variants": rows})
    return {"id": doc["id"], "savedAt": doc.get("savedAt"), "summary": counts, "scenes": scenes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("html", type=Path)
    parser.add_argument("--dir", type=Path, action="append", default=[], help="Ещё одна папка для поиска")
    parser.add_argument("--file", type=Path, help="Явный путь к результатам")
    parser.add_argument("--all", action="store_true", help="Включить все исходные варианты")
    args = parser.parse_args()
    try:
        book = material(args.html)
        path, doc, warnings = locate(args.html, book, args.dir, args.file)
        out = {"file": str(path), "warnings": warnings, **report(doc, args.all)}
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        parser.error(str(e))


if __name__ == "__main__":
    main()
