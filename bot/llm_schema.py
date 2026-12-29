"""Контракты ответов. Решения о содержании остаются в промптах."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from . import about, formatting, moods
from .config import DOMAINS
from .groups.authors import CODE
from .lisa_text import MAX_SENTENCES, contains_link, paragraph, sentence_count, war_paragraph
from .voice import MaskProposal

Text = Annotated[str, StringConstraints(pattern=r"\S")]


@dataclass(frozen=True)
class Completion:
    raw: str = field(repr=False)
    model: str
    request_id: str | None = None

    @classmethod
    def from_response(cls, response, model: str) -> Completion:
        choices = getattr(response, "choices", None)
        message = getattr(choices[0], "message", None) if choices else None
        content = getattr(message, "content", None)
        return cls(content if isinstance(content, str) else "", model, getattr(response, "id", None))


class Reply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, allow_inf_nan=False)


class PublicText(Reply):
    text: Text


class LisaComposition(PublicText):
    model_config = ConfigDict(extra="forbid")
    mood: Text


class PlainDialogue(LisaComposition):
    @field_validator("text")
    @classmethod
    def no_blank_lines(cls, text: str) -> str:
        if any(not line.strip() for line in text.strip().splitlines()):
            raise ValueError("Реплика должна быть без пустых строк")
        return text


class Dialogue(PlainDialogue):
    quote: formatting.Fragment | None = None


class Styled(LisaComposition):
    spans: list[formatting.Span] = Field(default_factory=list, max_length=formatting.MAX_SPANS)

    @model_validator(mode="after")
    def validate_spans(self):
        formatting.resolve(self.text, self.spans, self.format_mode())
        return self

    def format_mode(self):
        return "reaction"


class LisaQuestion(Styled):
    def format_mode(self):
        return "question"

    text: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"[^?\s][\s\S]*\?$")]


class LisaThought(LisaComposition):
    text: Annotated[str, StringConstraints(
        strip_whitespace=True, max_length=formatting.THOUGHT_LIMIT, pattern=r"^[^?？\r\n]+$",
    )]

    @field_validator("text")
    @classmethod
    def short_thought(cls, text: str) -> str:
        if sentence_count(text) > 2:
            raise ValueError("В мысли Лизы допустимы одно или два предложения")
        return text


class GroupReturn(PlainDialogue):
    text: Annotated[str, StringConstraints(max_length=300, pattern=r"\S")]


class WarEntry(LisaComposition):
    heading: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[^\r\n]+$")]
    dateline: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[^\r\n]*$")]
    text: Annotated[str, AfterValidator(war_paragraph), StringConstraints(max_length=300, pattern=r"\S")]
    lead: Annotated[str, StringConstraints(strip_whitespace=True, max_length=140, pattern=r"^[^\r\n]+$")]
    anchor: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"\S")]

    @field_validator("text", "heading", "dateline", "lead")
    @classmethod
    def without_links(cls, text):
        if contains_link(text):
            raise ValueError("В реплике не должно быть ссылок")
        return text

    @model_validator(mode="after")
    def with_lead(self):
        for prefix in (self.heading, self.dateline, self.lead):
            if prefix and (len(prefix) + 1 + len(self.text) > 300 or CODE.search(prefix)):
                raise ValueError("Первая строка не подходит для публикации")
        if self.anchor not in self.text:
            raise ValueError("Фраза для ссылки должна дословно входить в реплику")
        return self


class LisaWaiting(Reply):
    form: Literal["terminal", "spoiler", "folder"] = "terminal"
    model_config = ConfigDict(extra="forbid")
    folders: list[Annotated[str, StringConstraints(
        strip_whitespace=True, max_length=30, pattern=r"^[\p{L}\d][\p{L}\d ,!«»—()-]*$",
    )]] = Field(min_length=1, max_length=2)
    filename: Annotated[str, StringConstraints(
        max_length=40, pattern=r"^[\p{L}\d][\p{L}\d_-]*\.(txt|doc|pdf|jpg|mp3)$",
    )]


class PlainEntry(LisaComposition):
    @field_validator("text")
    @classmethod
    def diary_entry(cls, text: str) -> str:
        text = paragraph(text)
        if sentence_count(text) > MAX_SENTENCES:
            raise PydanticCustomError("lisa_too_long", "Больше трёх предложений в записи Лизы")
        return text


class LisaEntry(PlainEntry, Styled):
    def format_mode(self):
        return "free"


DIALOGUE_BATCH_SIZE = 4


class MemoryItem(Reply):
    turn: int = Field(ge=0, lt=DIALOGUE_BATCH_SIZE)
    kind: Literal["fact", "episode"]
    topic: Text = Field(max_length=120)
    detail: Text = Field(max_length=600)
    keywords: list[Annotated[Text, Field(max_length=100)]] = Field(max_length=12)


class DialogueMemory(Reply):
    items: list[MemoryItem] = Field(max_length=12)


class Question(Reply):
    question: Text
    domain: Literal[*DOMAINS]


class Reaction(Reply):
    reaction: Text


class Exhibit(Reply):
    title: Text
    fragment: Text
    comment: str | None = None


class CollectorReaction(Reaction):
    exhibit: Exhibit | None


class Guidance(Reply):
    rules: list[Text]


class Delta(Reply):
    aspect: Literal[*sorted(about.ASPECTS)]
    summary: Text
    quote: Text
    confidence: float = Field(ge=0, le=1)


class Analysis(Reply):
    personality_delta: list[Delta]


class Mood(Reply):
    sign: Literal[*moods.SIGNS]
    energy: Literal[*moods.ENERGY]
    direction: Literal[*moods.DIRECTION]
    quality: Literal[*moods.QUALITIES]
    dominance: Literal[*moods.DOMINANCE]


class InsufficientData(Reply):
    insufficient_data: Literal[True]

    @field_validator("insufficient_data", mode="before")
    @classmethod
    def boolean_flag(cls, value):
        # Для Literal[True] Pydantic также принимает число 1.
        if not isinstance(value, bool):
            raise ValueError("Ожидался логический признак.")
        return value


class MetadataUpdate(Reply):
    field: Literal[*tuple(about.PROFILE_LABELS)]
    delta_ids: list[Text] = Field(min_length=1)
    reason: Text


class AboutProfile(Reply):
    speech_register: Text | None = Field(alias="register")
    tone: Text | None
    openness: int | None = Field(ge=1, le=5)
    provocation_tolerance: Literal["low", "medium", "high"] | None
    thought_flow: Text | None
    direct_questions_attitude: Literal["welcomes", "needs_context", "avoids", "context_dependent"] | None
    metadata_updates: list[MetadataUpdate]
    profile: Text


class Fact(Reply):
    kind: Literal["состояние", "обстоятельство", "намерение", "действие", "способ", "результат", "открытая история"]
    topic: Text
    detail: Text
    quote: Text


class Entry(Reply):
    facts: list[Fact]


class Link(Reply):
    number: int = Field(ge=0)
    story: Text
    relation: Literal["повторение", "изменение", "от намерения к действию", "результат", "противоречие"]


class Links(Reply):
    links: list[Link]


class Observation(PublicText):
    sources: list[Text]


class Week(Reply):
    observations: list[Observation]


def _without_author_code(answer):
    # Зарезервированный формат запрещён в публичной реплике. Повторяется только шаг написания.
    if CODE.search(answer.text):
        raise PydanticCustomError("author_code", "В ответе присутствует служебный код автора")
    return answer


_COMPOSITIONS = {
    "lisa_dialogue": Dialogue, "lisa_question": LisaQuestion, "lisa_thought": LisaThought,
    "lisa_entry": LisaEntry, "lisa_poem": LisaComposition, "lisa_war": WarEntry,
}


GROUP_SCHEMAS = {
    task: TypeAdapter(Annotated[model, AfterValidator(_without_author_code)])
    for task, model in {
        **_COMPOSITIONS, "return": GroupReturn, "sunday": PlainEntry, "plain": PlainDialogue,
    }.items()
}

SCHEMAS = {name: TypeAdapter(schema) for name, schema in {
    **_COMPOSITIONS,
    "lisa_waiting": LisaWaiting,
    "lisa_memory": DialogueMemory, "lisa_reaction": PlainEntry, "lisa_plain": PlainDialogue,
    "ask": Question, "reaction": Reaction, "miniature": PublicText,
    "collector": CollectorReaction, "lisa-diary": PublicText, "collection-tour": PublicText,
    "communication": Guidance, "select_mask": MaskProposal, "process": Analysis,
    "mood": Mood | InsufficientData, "about": AboutProfile, "diary-entry": Entry,
    "diary-links": Links, "diary-mirror": PublicText, "diary-week": Week,
}.items()}
