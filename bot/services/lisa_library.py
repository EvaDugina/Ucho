"""Эталон принадлежит редакции. Условия принадлежат реплике, порядок и вводная — инструкции."""
from __future__ import annotations

from hashlib import sha256
from typing import Literal

from pydantic import Field

from ..lisa_text import paragraph
from ..voice_config import Strict, Text

BLOCKS = {
    "place": "Место",
    "circumstances": "Обстоятельства жизни",
    "dreams": "Обители мечтаний",
}
FILES = {key: f"apples/{key}.md" for key in BLOCKS}
TARGETS = {"diary": "Дневник", "dialogue": "Разговор", "poem": "Стихи", "extra": "Дополнительные примеры"}

# Номера исходного собрания используются только при первом разборе старой редакции.
_REQUIREMENTS = {
    "place": {9, 11, 13, 22, 38, 43, 51, 56, 67, 80},
    "circumstances": {8, 16, 20, 38, 41, 52, 56, 63, 67, 89, 101},
    "dreams": {8, 53},
}


class Use(Strict):
    order: int = Field(ge=0, le=1_000_000)
    cue: str = Field(default="", max_length=10000)
    replaces: str | None = None


class Line(Strict):
    text: Text
    requires: list[Literal["place", "circumstances", "dreams"]] = Field(default_factory=list)
    uses: dict[str, Use] = Field(default_factory=dict)


def _parts(text):
    return [s.strip() for s in text.replace("\r\n", "\n").strip().split("\n\n") if s.strip()]


def _pairs(text):
    for part in _parts(text):
        if not part.startswith("#") and "\n" in part:
            yield part.split("\n", 1)


def _digest(value):
    return sha256(value.encode()).hexdigest()


class Library(Strict):
    items: dict[str, Line] = Field(default_factory=dict)
    # При импорте старого формата отличаем правку исходных текстов от правки карточек.
    imported: dict[str, str] = Field(default_factory=dict)

    def sync(self, edition, corpus, samples):
        moods = edition.moods
        changed = False
        stamp = _digest(corpus)
        if self.imported.get("diary") != stamp:
            entries = [s for s in _parts(corpus) if not s.startswith("## ")]
            # Сохраняем идентификаторы при перестановке абзацев через прежний редактор.
            old = {line.text: key for key, line in self.items.items() if key.startswith("d:")}
            reserved = {old[s] for s in entries if s in old}
            free = iter(f"d:{n}" for n in range(1, len(entries) + 1) if f"d:{n}" not in reserved)
            seen = set()
            for n, text in enumerate(entries, 1):
                key = old.get(text)
                if key is None or key in seen:
                    key = next(free)
                seen.add(key)
                if key not in self.items:
                    self.items[key] = Line(text=text, uses={"diary": Use(order=n)},
                                           requires=[k for k, ids in _REQUIREMENTS.items() if n in ids])
                    changed = True
                item = self.items[key]
                item.text = text
                if "diary" in item.uses:
                    item.uses["diary"].order = n
            for key in list(self.items):
                if key.startswith("d:") and key not in seen:
                    del self.items[key]
            self.imported["diary"] = stamp
        if changed or self.imported.get("moods") != edition.mood_set:
            for key, line in self.items.items():
                if key.startswith("d:"):
                    line.uses = {k: v for k, v in line.uses.items() if k in TARGETS}
            for mood, (_, _, indices) in moods.items():
                for pos, number in enumerate(indices):
                    if line := self.items.get(f"d:{number}"):
                        line.uses[mood] = Use(order=pos)
            self.imported["moods"] = edition.mood_set

        if self.imported.get("dialogue") != _digest(samples):
            pairs = list(_pairs(samples))
            for n, (cue, text) in enumerate(pairs, 1):
                line = self.items.setdefault(f"s:{n}", Line(text=text))
                line.text = text
                line.uses["dialogue"] = Use(order=n, cue=cue)
            for key in list(self.items):
                if key.startswith("s:") and key[2:].isdecimal() and int(key[2:]) > len(pairs):
                    del self.items[key]
            self.imported["dialogue"] = _digest(samples)

        # Личные оценки сюда не попадают. В examples уже только отобранные автором.
        selected = {f"x:{ex.id}": ex for ex in edition.examples}
        for key, ex in selected.items():
            stamp = _digest(ex.input + "\0" + ex.answer)
            if self.imported.get(key) != stamp:
                line = self.items.setdefault(key, Line(text=ex.answer))
                line.text = ex.answer
                line.uses["extra"] = Use(order=len(self.items), cue=ex.input)
                self.imported[key] = stamp
        for line in self.items.values():
            use = line.uses.get("extra")
            if use and use.replaces and use.replaces.startswith("x:") and use.replaces not in selected:
                del line.uses["extra"]
        for key in list(self.items):
            if key.startswith("x:") and key not in selected:
                self.items[key].uses.pop("extra", None)
                self.imported.pop(key, None)
                if not self.items[key].uses and not any(
                    use.replaces == key for line in self.items.values() for use in line.uses.values()
                ):
                    del self.items[key]
        variants = set()
        for key, line in self.items.items():
            if not key or len(line.requires) != len(set(line.requires)):
                raise ValueError("Проверьте номер и условия эталона.")
            for target, use in line.uses.items():
                if target not in TARGETS and target not in moods:
                    raise ValueError("Неизвестная инструкция эталона.")
                if use.replaces is None:
                    continue
                original = self.items.get(use.replaces)
                if not original or use.replaces == key:
                    raise ValueError("Не найден исходный эталон отдельного варианта.")
                pair = (target, use.replaces)
                if pair in variants or target in original.uses:
                    raise ValueError("Оставьте один вариант реплики для этой инструкции.")
                variants.add(pair)

    def selected(self, target, enabled):
        return sorted(((key, line, line.uses[target]) for key, line in self.items.items()
                       if target in line.uses and all(k in enabled for k in line.requires)),
                      key=lambda row: row[2].order)

    def diary(self, corpus, mood, enabled):
        chosen = self.selected(mood, enabled)
        # Отключённый вариант не возвращает на его место исходник.
        excluded = {line.uses[mood].replaces for line in self.items.values()
                    if mood in line.uses and line.uses[mood].replaces}
        # Заголовки исходной тетради остаются в редакторе, пустые разделы не передаём.
        headings = {}
        index = 0
        for part in _parts(corpus):
            if part.startswith("## "):
                headings[index + 1] = part
            else:
                index += 1
        blocks = []
        pending = ""
        previous = 0
        for key, line, use in self.selected("diary", enabled):
            for position in range(previous + 1, min(use.order, index) + 1):
                if position in headings:
                    pending = headings[position]
            previous = use.order
            if key in excluded:
                continue
            if pending:
                if "circumstances" not in enabled:
                    pending = pending.replace("На волю, в гости, на чужую свадьбу", "В гости, на чужую свадьбу")
                blocks.append(pending)
                pending = ""
            blocks.append(line.text)
        return "\n\n".join(blocks), [paragraph(line.text) for _, line, _ in chosen]

    def dialogue(self, samples, enabled):
        entries = self.selected("dialogue", enabled)
        blocks = []
        introduction = []
        pending = []
        n = 0
        for part in _parts(samples):
            if part.startswith("#") or "\n" not in part:
                if part.startswith("#"):
                    pending.clear()
                if not n and not pending and not part.startswith("#"):
                    introduction.append(part)
                else:
                    pending.append(part)
                continue
            n += 1
            for _, line, use in entries:
                if use.order == n:
                    blocks.extend(pending)
                    pending.clear()
                    blocks.append((use.cue + "\n" + line.text).strip())
        for _, line, use in entries:
            if use.order > n or use.order == 0:
                blocks.append((use.cue + "\n" + line.text).strip())
        if not n:
            blocks = [samples.strip(), *blocks]
        elif blocks:
            blocks = [*introduction, *blocks]
        return "\n\n".join(blocks) + ("\n" if blocks and samples.endswith("\n") else "")
