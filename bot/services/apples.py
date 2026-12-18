"""Общий голос Telegram и локальной студии. Генератор не читает хранилище."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import model_validator

from ..voice_config import SPEECH, TRAITS, Edition, Persona, ReactionOptions, check_speech

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
MODES = ("reaction", "free", "weather")
OPPOSITE = {"direct": "indirect", "indirect": "direct"}
MASK = "apples"
MASK_FILE = "masks/lisa-apples.md"
EXAMPLES_FILE = "apples/examples.txt"
PUBLICATION = PROMPTS / "published" / "apples.json"
STEPS = {
    "reaction": ("Реакция Лизы", "apples/reaction.md", 0.85),
    "free": ("Свободная запись", "apples/free.md", 0.85),
    "weather": ("Запись по погоде", "apples/weather.md", 0.85),
}
SHARED = {"core/lisa.md": "Личность Лизы", MASK_FILE: "Лиза в яблоках",
          "apples/format.md": "Формат ответа", EXAMPLES_FILE: "103 эталонные реплики"}
LABELS = {**SHARED, **{path: title for title, path, _ in STEPS.values()}}
OPTIONS = ReactionOptions(mood=False, auto_mask=False, process=False, profile=False, history=False,
                          previous=False, guidance=False, source=False, base=False)


@lru_cache
def _source(path):
    return (PROMPTS / path).read_text("utf-8")


def _with_headings(text):
    """В старых снимках между репликами нет заголовков. Сохраняем правки редактора."""
    template = _source(EXAMPLES_FILE).strip().split("\n\n")
    entries = iter(reference_lines(text))
    parts = [block if block.startswith("## ") else next(entries, "") for block in template]
    return "\n\n".join(parts) + "\n"


def reference_lines(text):
    blocks = [block.strip() for block in text.strip().split("\n\n")]
    return [block for block in blocks if block and not block.startswith("## ")]


class AppleEdition(Edition):
    """Снимок редактора с одним голосом. Импорт и Arena подчиняются тем же правилам."""

    @model_validator(mode="before")
    @classmethod
    def read_legacy(cls, data):
        # Прежняя редакция автоматически дополняла каталог встроенными масками.
        return data

    @model_validator(mode="after")
    def valid(self):
        if self.masks.keys() != {MASK} or self.prompts.keys() != LABELS.keys() or self.temperatures.keys() - STEPS.keys():
            raise ValueError("Доступна только редакция «Лиза в яблоках».")
        m = self.masks[MASK]
        if not m.active or m.archived or m.auto or m.facets or m.text != self.prompts[MASK_FILE]:
            raise ValueError("Оставьте активной маску «Лиза в яблоках» без автовыбора.")
        if self.traits.keys() != TRAITS.keys() or any(not 1 <= x <= 5 for x in self.traits.values()):
            raise ValueError("Значения шкал должны быть от 1 до 5.")
        if any(x.mask != MASK or x.task != "reaction" for x in self.examples):
            raise ValueError("Примеры доступны для реакций Лизы.")
        corpus = self.prompts[EXAMPLES_FILE]
        if len(reference_lines(corpus)) != 103:
            raise ValueError("Сохраните 103 эталонные реплики, разделяя их пустыми строками.")
        if not any(line.startswith("## ") for line in corpus.splitlines()):
            self.prompts[EXAMPLES_FILE] = _with_headings(corpus)
            original = _source(MASK_FILE)
            if m.text.strip() == original.split("\n\n", 1)[0]:
                m.text = self.prompts[MASK_FILE] = original
        check_speech(self.speech)
        check_speech(self._configured_speech("reaction", MASK))
        options = self.reaction_options or OPTIONS
        self.reaction_options = OPTIONS.model_copy(update={k: getattr(options, k) for k in ("traits", "speech", "examples")})
        self.mood_enabled = False
        return self

    def available(self, auto=False, *, task="reaction"):
        return self.masks if not auto and task in MODES else {}

    def manual_mask(self, selected=None):
        return MASK

    def temperature(self, task, mask, default):
        value = self.masks[MASK].temperature
        return self.temperatures.get(task, default) if value is None else value

    def sections(self, task, mask=MASK, form=None):
        if mask not in self.available(task=task):
            raise ValueError("Выберите действие Лизы.")
        parts = {"Личность Лизы": self.prompts["core/lisa.md"].strip(), "Маска": self.masks[MASK].text.strip()}
        if self.reaction.traits:
            parts["Характер"] = "\n".join(filter(None, (v[3][self.traits[k]-1] for k, v in TRAITS.items())))
        if self.reaction.speech:
            parts["Речь"] = "\n".join(
                f"{SPEECH[k][0]} — " + (" · ".join(v) if isinstance(v, list) else str(v))
                for k, v in self.speech_rules(task, MASK).items() if v
            )
        parts["Формат ответа"] = self.prompts["apples/format.md"].strip()
        parts["Эталоны речи"] = "# Эталоны речи Лизы в яблоках\n\n" + self.prompts[EXAMPLES_FILE].strip()
        if task == "reaction" and self.reaction.examples and self.examples:
            parts["Примеры"] = "Дополнительные образцы стиля\n" + json.dumps(
                [{"ситуация": x.input, "реплика": x.answer} for x in self.examples], ensure_ascii=False)
        instruction = self.prompts[STEPS[task][1]].strip()
        if form:
            instruction += f"\nНа этот раз выбор уже сделан. Обязательно используй форму {form}."
        parts["Задача"] = "Текущая задача\n\n" + instruction
        return {k: v for k, v in parts.items() if v}


def baseline():
    prompts = {path: _source(path) for path in LABELS}
    mask = Persona(name="Лиза в яблоках", text=prompts[MASK_FILE],
                   description="Лиза сама выбирает настроение и форму отклика.")
    return AppleEdition(prompts=prompts, temperatures={}, masks={MASK: mask})


def load_project(path=PUBLICATION):
    return AppleEdition.model_validate_json(path.read_bytes()) if path.exists() else baseline()


@lru_cache
def published():
    return load_project()


def validate_prompts():
    samples = reference_lines(_source(EXAMPLES_FILE))
    if len(samples) != 103 or len(set(samples)) != 103:
        raise ValueError("Нужны все 103 эталонные реплики без повторов")
    baseline()
    published()


async def generate(mode: str, *, text: str = "", form: str | None = None,
                   weather: dict | None = None) -> dict:
    from .. import llm, model_context

    if mode not in MODES or (mode == "reaction") != bool(text.strip()):
        raise ValueError("Для реакции нужна одна запись")
    if form is not None and (mode != "reaction" or form not in OPPOSITE):
        raise ValueError("Неизвестный вариант реакции")
    if (mode == "weather") != (weather is not None):
        raise ValueError("Проверь погоду для выбранного режима")

    task = "lisa_entry"
    data = {}
    if mode == "reaction":
        task = "lisa_" + (form or "reaction")
        data = {"message": text}
    elif mode == "weather":
        data = {"weather": weather}
    active = model_context.experiment.get()
    edition = active.edition if active and isinstance(getattr(active, "edition", None), AppleEdition) else published()
    sections = edition.sections(mode, form=form)
    if active and isinstance(getattr(active, "edition", None), AppleEdition):
        active.apple_mode, active.apple_form, active.apple_sections = mode, form, sections
    system = "\n\n".join(sections.values())
    return await llm.generate_json(task, [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ], temperature=edition.temperature(mode, MASK, 0.85))


if __name__ == "__main__":
    validate_prompts()
