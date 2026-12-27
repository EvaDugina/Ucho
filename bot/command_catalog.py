"""Единые описания действий. Новый источник запуска разрешается явно."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Mode:
    key: str
    title: str
    prompt: str
    task: str
    route: str = "margins"
    temperature: float = 0.85


@dataclass(frozen=True)
class PublicationMode:
    title: str
    behavior: str
    form: str
    audiences: tuple[str, ...]


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    modes: tuple[Mode, ...] = ()
    sources: tuple[str, ...] = ()
    public: bool = False
    hidden: bool = False
    delegated: bool = False
    publication: PublicationMode | None = None
    triggers: tuple[str, ...] = ("telegram",)


ALL = ("none", "company", "one")
COMMANDS = (
    Command("liza", "Выбрать, о чём мне написать в дневнике", (
        Mode("free", "Свободная запись", "apples/free.md", "lisa_entry"),
        Mode("weather", "Запись по погоде", "apples/weather.md", "lisa_entry"),
    ), ("weather", "time", "place"), delegated=True,
        publication=PublicationMode("Дневник", "Сделать дневниковую запись", "текст", ("none",)),
        triggers=("telegram", "studio", "draft")),
    Command("poem", "Визуальная поэзия", (
        Mode("poem", "Визуальная поэзия", "apples/poem.md", "lisa_poem"),
    ), ("time",), delegated=True,
        publication=PublicationMode("Стихотворение", "Сочинить стихотворение", "текст с сохранением вёрстки", ALL),
        triggers=("telegram", "studio", "draft", "scheduled_draft")),
    Command("ask", "Оставить вопрос в воздухе", (
        Mode("question", "Вопрос Лизы", "apples/question.md", "lisa_question", "reaction"),
    ), ("history", "memory", "time"), delegated=True,
        publication=PublicationMode("Задать вопрос", "Задать вопрос", "текст", ("company", "one")),
        triggers=("telegram", "studio", "draft")),
    Command("muse", "Мысль Лизы вслух", (
        Mode("thought", "Мысль Лизы", "apples/thought.md", "lisa_thought", "reaction"),
    ), ("history", "memory", "time"), delegated=True,
        publication=PublicationMode("Мысль вслух", "Поделиться мыслью вслух", "текст", ("none",)),
        triggers=("telegram", "studio", "draft")),
    Command("pebble", "Бросить камень", public=True, triggers=("telegram", "studio")),
    Command("war", "Военное положение Лизы"),
    Command("news", "Отклик Лизы на новость о войне",
            publication=PublicationMode("Новости", "Откликнуться на новость о войне", "текст", ALL),
            triggers=("telegram", "draft")),
    Command("send", "Подготовить публикацию в беседы"),
    Command("admin", "Управление беседами и состояние бота"),
    Command("waiting", "Заглянуть в мои личные файлы", delegated=True),
    Command("start", "Начать работу с ботом", hidden=True, public=True),
)


def index(commands):
    names, modes = {}, {}
    for command in commands:
        if command.name in names:
            raise ValueError("Повторное имя команды")
        names[command.name] = command
        for mode in command.modes:
            if mode.key in modes or mode.key == "reaction":
                raise ValueError("Повторное имя режима")
            modes[mode.key] = command
    return names, modes


BY_NAME, BY_MODE = index(COMMANDS)
ENTRIES = {c.name: c.modes[0].key for c in COMMANDS if c.modes and "telegram" in c.triggers}
MODES = {m.key: m for c in COMMANDS for m in c.modes}
ROUTES = {m.task: m.route for m in MODES.values()}
DELEGATED = tuple(c.name for c in COMMANDS if c.delegated)
# В сохранённых черновиках и журнале жанр новостной записи по-прежнему называется war.
PUBLICATIONS = {c.modes[0].key if c.modes else ("war" if c.name == "news" else c.name): c.publication for c in COMMANDS
                if "draft" in c.triggers and c.publication}
