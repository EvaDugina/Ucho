"""Build a self-contained editable speech reader from UTF-8 JSON."""
import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "reader.html"
MARK = "__SPEECH_VARIANTS_DATA__"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def keys(obj, where, required, optional=()):
    require(isinstance(obj, dict), f"{where} должен быть объектом")
    for name in (*required, *optional):
        if name not in obj and name in optional:
            continue
        value = obj.get(name)
        require(isinstance(value, str) and value.strip(), f"{where}.{name} должен содержать текст")
        if name == "id":
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value),
                    f"{where}.id должен быть коротким латинским идентификатором")


def items(obj, field, where):
    rows = obj.get(field)
    require(isinstance(rows, list) and rows, f"{where}.{field} должен быть непустым списком")
    used = set()
    for i, row in enumerate(rows):
        here = f"{where}.{field}[{i}]"
        keys(row, here, ("id",))
        require(row["id"] not in used, f"Повтор id в {here}")
        used.add(row["id"])
        yield row, here


def build(doc):
    keys(doc, "data", ("id", "title"), ("intro", "brand"))
    if "legend" in doc:
        require(isinstance(doc["legend"], dict), "legend должен быть словарём")
        require(all(k.strip() and isinstance(v, str) and v.strip() for k, v in doc["legend"].items()),
                "В legend ожидаются подписи и пояснения")
    for scene, path in items(doc, "scenes", "data"):
        keys(scene, path, ("title",), ("group", "context", "mood"))
        if "source" in scene:
            source = scene["source"]
            keys(source, path + ".source", ("label", "url"))
            url = urlsplit(source["url"])
            require(url.scheme in {"https", "http"} and url.hostname, f"Проверьте ссылку в {path}")
        for v, loc in items(scene, "variants", path):
            keys(v, loc, ("text",), ("label", "form"))
            require(isinstance(v.get("verse", False), bool), f"В {loc}.verse ожидается true либо false")
            v["text"] = v["text"].replace("\r\n", "\n").replace("\r", "\n")
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    raw = raw.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    html = TEMPLATE.read_text(encoding="utf-8")
    require(html.count(MARK) == 1, "Нарушена структура шаблона")
    return html.replace(MARK, raw)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input", type=Path)
    cli.add_argument("output", help="Путь к HTML или - для вывода в stdout")
    args = cli.parse_args()
    try:
        html = build(json.loads(args.input.read_text(encoding="utf-8-sig")))
        if args.output == "-":
            sys.stdout.buffer.write(html.encode("utf-8"))
        else:
            dest = Path(args.output)
            require(dest.suffix.lower() in {".html", ".htm"}, "Выходной файл должен иметь расширение .html")
            require(dest.resolve() not in {args.input.resolve(), TEMPLATE.resolve()}, "Выберите другой выходной файл")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(html, encoding="utf-8")
    except (OSError, ValueError) as exc:
        cli.error(str(exc))


if __name__ == "__main__":
    main()
