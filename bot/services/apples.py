"""Общий голос Telegram и локальной студии. Генератор не читает хранилище."""
from __future__ import annotations

import json
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import (
    ConfigDict,
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationInfo,
    create_model,
    model_validator,
)

from .. import command_catalog, formatting, lisa_mode
from ..groups import authors
from ..lisa_text import MAX_SENTENCES, paragraph
from ..voice_config import SPEECH, Edition, Persona, ReactionOptions, check_speech
from . import garden_time, wartime
from .lisa_library import BLOCKS, FILES, Library

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
COMMAND_MODES = command_catalog.ENTRIES
MODES = ("reaction", *command_catalog.MODES)
SOURCES = {"history": "История", "memory": "Память", "weather": "Погода", "time": "Время", **BLOCKS}
LEGACY_SOURCES = {
    "reaction": ("history", "memory", "time"),
    **{c.modes[0].key: c.sources for c in command_catalog.COMMANDS if c.modes},
}
DEFAULT_SOURCES = {
    key: (*values, "circumstances", *(("dreams",) if key == "free" else ()))
    for key, values in LEGACY_SOURCES.items()
}


def initial_sources():
    return {mode: list(values) for mode, values in DEFAULT_SOURCES.items()}


WEATHER_FIELDS = ("condition", "temperature_c", "feels_like_c", "precipitation_mm", "wind_m_s")
PLACE_FILE = "apples/place.md"
DIALOGUE = "masks/lisa-dialogue.md"
DIALOGUE_CHOOSER = "apples/dialogue-choose.md"
SAMPLES = "apples/dialogue-examples.md"
# У самостоятельных разговорных реплик нет входящего message.
DIALOGUE_MODES = {"question", "thought"}
REACTION_VOICE = (
    "Откликнись от первого лица, без обращения к собеседнику. Даже в ответ на вопрос говори для себя. "
    "Исключи «ты», «вы», «твой», «ваш» во всех падежах и глаголы второго лица даже без местоимения. "
    "Не зови по имени, не давай советов, не приглашай к совместному действию и не задавай встречных вопросов."
)
GREETING = "apples/greeting.md"
_LEGACY_GREETINGS = [
    "Я Лиза. А как мне тебя называть, когда я на тебя сержусь?",
    "Я сегодня решила первой заговорить с тобой. Что у тебя хорошего?",
    "Мне хочется услышать от тебя какую-нибудь мелочь. Что тебя сегодня рассмешило?",
    "Я опять всё выдумала за тебя. Расскажешь, как у тебя на самом деле прошёл день?",
]
_PREVIOUS_GREETINGS = [
    "Гречневая крупа. Откуда такая нежность?",
    "Двое едят вишни из одной миски. С какой по счёту вишни им уже можно целоваться?",
    "Я бы велела по воскресеньям подавать всему городу завтрак в постель. Только кто бы кому его нёс?",
    "Человек занимает за столом совсем немного места. Отчего же, когда он уходит, пустеет вся комната?",
]
GROUP_FIRST = "masks/lisa-group-first.md"
GROUP_CHOICE = "apples/group-choice.md"
GROUP_PUBLICATION = "apples/group-publication.md"
GROUP_FILES = {GROUP_CHOICE: "Выбор адресата", GROUP_PUBLICATION: "Публикация в беседу"}
MEMORY = "apples/dialogue-memory.md"
DIALOGUE_FILES = {
    DIALOGUE_CHOOSER: "Настроение в разговоре",
    DIALOGUE: "Разговор от лица Лизы", SAMPLES: "Примеры прямой речи",
    GREETING: "Реплики после зеркальца", MEMORY: "Память разговора",
}
MASK = "apples"
DESCRIPTION = "Лиза пишет о своём. Настроение меняет и предмет записи, и манеру речи."
MASK_FILE = "masks/lisa-apples.md"
LANGUAGE_FILE = "apples/language.md"
POEM_FILE = "apples/poem.md"
WAR_FILE = "apples/war.md"
WAR_CHOICE = "apples/war-choice.md"
WAR_EXAMPLES = "apples/war-examples.md"
QUESTION_FILE = "apples/question.md"
THOUGHT_FILE = "apples/thought.md"
EXAMPLES_FILE = "apples/examples.txt"
ORIGINAL_COUNT = 103
REFERENCE_COUNT = 105
PUBLICATION = PROMPTS / "published" / "apples.json"
STEPS = {
    "reaction": ("Реакция Лизы", "apples/reaction.md", 0.85),
    **{key: (m.title, m.prompt, m.temperature) for key, m in command_catalog.MODES.items()},
}
CHOOSER = "apples/choose.md"
CHOOSE_TASK = "lisa_choose"
ANOTHER = "apples:another"
ANOTHER_LABEL = "Ещё вариант"
# Снимки «Своей жизни» должны получать прежние подсказки и подборки даже в сравнении.
_DIARY_MOODS = {
    "artist": ("Чего не хватает для затеи, что и у кого пустить в дело", (94, 69, 91, 95, 96, 70)),
    "romance": ("Чужие тайны, нескромные подробности, удовольствие от греха", (68, 90, 79, 31, 93, 77, 28, 49)),
    "mischief": ("Вольности с собственной особой, признания и небылицы", (1, 24, 17, 2, 29, 19, 18, 33, 34)),
    "isolation": ("Пропущенная жизнь, тоска, незаконченные дела", (8, 42, 54, 41, 45, 63, 46, 6, 44)),
    "happiness": ("Неожиданная радость оттого, что живёшь, удовольствие от собственного общества", (57, 60, 23, 61, 64, 59, 37, 20)),
    "pride": ("Сравнение, несправедливость, обида, тщеславие и зависть", (56, 22, 67, 3, 62)),
    "appetite": ("Свойства желанной вещи, телесное удовольствие, жажда красоты", (85, 27, 84, 32, 99, 65, 97, 82, 83)),
    "faith": ("Частные дела с Богом, благодарность, сомнение и обида", (71, 74, 80, 78, 75, 81, 73, 76, 47)),
    "plain": ("Обыкновенный день, домашние дела, случайное воспоминание", (4, 15, 9, 5, 10, 39, 12, 11, 14, 7, 48)),
}
# Номера записей в авторском собрании, начиная с единицы. Текст берём из самой версии.
_HOUSE_MOODS = {
    "artist": ("Прихоть", "Срочная затея, страсть распоряжаться и беспощадный глаз художницы",
               (91, 94, 36, 95, 69, 96, 70)),
    "romance": ("Искушение", "Светские приличия, разгаданная тайна и удовольствие от собственного греха",
                (66, 31, 79, 93, 28, 77)),
    "mischief": ("Озорство", "Вольности с собственной репутацией, невозмутимые небылицы",
                 (1, 24, 2, 17, 29, 18, 21, 19, 34)),
    "isolation": ("Тоска", "Пропущенная жизнь, бессонница, ужас и отчаяние",
                  (8, 58, 42, 63, 54, 41, 44, 46)),
    "happiness": ("Счастье", "Восторг оттого, что жива, радость от собственного общества",
                  (57, 23, 60, 35, 61, 20, 64, 104, 37)),
    "pride": ("Зависть", "Оскорблённое достоинство, болезненная зависть, отвращение к жалости",
              (67, 3, 22, 56, 70, 62)),
    "appetite": ("Жажда", "Телесная жажда жизни, расточительность и точность желания",
                 (82, 84, 27, 85, 32, 65, 99, 105, 83)),
    "faith": ("Вера", "Сомнение, торг, обида, надежда и благодарность в личных делах с Богом",
              (71, 74, 72, 78, 75, 81, 76, 73, 59)),
    "plain": ("Будничность", "Обыкновенный день, невольная привычка всё примечать, короткая весть о себе",
              (4, 9, 5, 15, 39, 10, 11, 50, 7, 14, 48)),
}
MOODS = {
    **_HOUSE_MOODS,
    "holiday": ("Услада", "Сама придумала, что проделать наедине с собой, и продлила удовольствие",
                (20, 23, 28, 60, 61, 64, 104, 105)),
    "gifts": ("Щедрость", "Кому бы что подарить. Размах щедрости и унижение оттого, что дарить нечего",
              (23, 30, 62, 68, 70, 78, 85, 101)),
    "shade": ("Наваждение", "Нужно верно передать увиденное. Ради оттенка или поворота лица прервёт признание",
              (9, 11, 15, 36, 39, 54, 69, 95)),
    "spite": ("Злорадство", "У великолепной затеи есть тайная причина. Какое удовольствие кому-нибудь досадить",
              (1, 56, 67, 77, 79, 91, 93, 94)),
    "memory": ("Трепет", "Страх утратить увиденное, спешка записать подробность или счастье вспомнить её",
               (10, 12, 41, 44, 49, 54, 55, 60, 63, 65, 105)),
    "at_once": ("Сумятица", "Два совершенно разных дела одинаково неотложны. Переходит от одного к другому",
                (35, 36, 39, 45, 53, 54, 55, 69, 73, 79)),
}

# Теги копируются в версию. Общими для всех редакций остаются только названия и ключи.
DEFAULT_MOOD_TAGS = {
    "artist": ("затея", "вдохновение", "самовластие", "нетерпение", "размах", "пустяк", "расчёт"),
    "romance": ("приличия", "любопытство", "нескромность", "сплетня", "исповедь", "грех", "удовольствие"),
    "mischief": ("самоирония", "брань", "самолюбование", "досада", "небылица", "невозмутимость"),
    "isolation": ("ожидание", "надежда", "утрата", "одиночество", "бессонница", "отчаяние"),
    "happiness": ("восторг", "испуг", "упоение", "стыд", "недоверие", "облегчение", "жизнелюбие"),
    "pride": ("любование", "обида", "тщеславие", "стыд", "гордость", "жалость", "унижение"),
    "appetite": ("аппетит", "чувственность", "нежность", "вкус", "расточительство", "укор", "упрямство"),
    "faith": ("молитва", "смирение", "нетерпение", "сомнение", "торг", "обида", "благодарность"),
    "plain": ("привычка", "покой", "усталость", "хозяйственность", "праздность", "наблюдательность"),
    "holiday": ("уединение", "выдумка", "смакование", "веселье", "неловкость", "довольство"),
    "gifts": ("подарки", "размах", "нищета", "вина", "благодарность", "унижение", "негодование"),
    "shade": ("свет", "оттенок", "точность", "красота", "горе", "восхищение", "бестактность"),
    "spite": ("обида", "месть", "мелочность", "размах", "изобретательность", "предвкушение", "торжество"),
    "memory": ("память", "нежность", "забвение", "страх", "спешка", "узнавание", "восторг"),
    "at_once": ("испуг", "любопытство", "жалость", "тщеславие", "потрясение", "деловитость", "нетерпение"),
}
# None оставляет выбор Лизе. Кнопка конкретной маски разрешает и прежнее настроение.
VARIANTS = {ANOTHER: None, **{f"apples:mood:{key}": key for key in MOODS}}
MOOD_FILES = {key: f"apples/moods/{key}.md" for key in MOODS}
MOOD_LABELS = {CHOOSER: "Выбор настроения", **{path: MOODS[k][0] for k, path in MOOD_FILES.items()}}
SHARED = {"core/lisa.md": "Личность Лизы", MASK_FILE: "Лиза в яблоках", LANGUAGE_FILE: "Язык и пунктуация",
          "apples/format.md": "Формат ответа", EXAMPLES_FILE: "Эталонные реплики"}
LABELS = {**SHARED, **MOOD_LABELS, **DIALOGUE_FILES, **GROUP_FILES, **{FILES[key]: label for key, label in BLOCKS.items()},
          **{path: title for title, path, _ in STEPS.values()}}
_LEGACY_MOOD_PATHS = (CHOOSER, *(MOOD_FILES[key] for key in _HOUSE_MOODS))
_LEGACY_PATHS = (LABELS.keys() - MOOD_LABELS.keys() - {LANGUAGE_FILE}) | set(_LEGACY_MOOD_PATHS)
OPTIONS = ReactionOptions(mood=False, auto_mask=False, process=False, profile=False, history=False,
                          previous=False, guidance=False, source=False, base=False)

# Ключи и положение ползунков сохраняются в версиях и сравнениях студии.
TRAITS = {
    "warmth": ("Теплота", "Сдержанно", "Нежно", [
        "Сохрани привязанность в тайне. Довольно одного наблюдения.",
        "Позволь нежности промелькнуть в мелочи.", "",
        "Твою привязанность сегодня трудно скрыть. Позволь себе бесцеремонную нежность.",
        "Ты можешь обожать до бесстыдства. Дай себе увлечься тем, что тебе дорого.",
    ]),
    "direct": ("Откровенность", "Намёком", "Без утайки", [
        "Оставь от происшествия одну подробность. Само происшествие можно утаить.",
        "Умолчи о причине своего поступка.", "",
        "Позволь себе признаться в своём желании без обиняков.",
        "Запиши о себе даже то, в чём тебе самой совестно признаться.",
    ]),
    "challenge": ("Своенравие", "Уступчиво", "Самовластно", [
        "Сегодня тебе легко примириться с обстоятельствами.",
        "Ты готова немного поступиться своей прихотью.", "",
        "Сегодня ты особенно разборчива в том, что тебе угодно.",
        "Тебе необходимо немедленно устроить всё по-своему, до последней мелочи.",
    ]),
}

# Узнаём только неизменённые файлы прежних редакций. Авторские правки
# в любом другом поле той же версии остаются на месте.
# При просмотре истории оставляем исходную интонацию каждой версии.
_PREVIOUS_ACTIVE_DEFAULTS = {
    "core/lisa.md": {"d464a6c700da5cd9d59ecf1365d612ff6a65ed5410ea18eecb0ea8da45fe9c6b"},
    PLACE_FILE: {"279fb10cf28266c9e8d4366d9414a944b6fafed6b2328c628b124e51d290af07"},
    "apples/free.md": {"ee2912bee4ae8e429b6cbe869bfe403d6da4002ba4e70c7a4e0f46f554850066"},
    "apples/moods/holiday.md": {"99bdbce1ce1e400e009c6c8ed283f2f0f32731d609bd673aef8e63cd106ceea8"},
    "apples/moods/isolation.md": {"48c9a7301cf5e9e960ffc007daa2ddda16462864cb3d9bc5a209c4b8799e3ded"},
    CHOOSER: {"d1f1064a731b3fad2c756f8cf3005f578ef61dedb2ea3f372d28ba14f8089882",
              "4990c6d3ea6878556be9ec0ec5a3a666921c546d6021450bf24e536471e56ff2"},
    "apples/format.md": {"2b777e3b48eca3f5e47eb8172b1b5a0dff293bc254286638f6fd56bc0d2d454f"},
    POEM_FILE: {"9c3934da92acca6aec4a9b1e0bda6cc0b21da9c06fca90e2138a49ad71d19577"},
    DIALOGUE_CHOOSER: {
        "90755002e6a305ee1427ae0f494b36f9a3ba2d519271587eb5210f58a503f126",
        "b35bca6ab690262b5a1fe8444373ca637c13fb791f07238e281a4530380066bc",
        "217f62bf6b43463dbed7043c497c557deec3bbad7fbf50f0a31cf0f0b7928a0c",
    },
    MEMORY: {"614325576b8373eba5d3ffd94246d8e3a5582feefa8b9a84de84a24fdedafb56"},
    QUESTION_FILE: {"876d70091d4811cc8befc268f1a9e1832aadc037cb8e310a6879dcd1f961daec"},
    DIALOGUE: {
        "ec7ac4fe1fad1375f9e44ec160f99ed0925138d4d279b3b60377ca523621109f",
        "3ca8510904033bbdb903e7ac600e74dfec513a0d4a3054d068179608f2afffad",
        "2142f17994a67fe26c0a99fb2b172042db28b8a0256acc08352d6cfe723a28d7",
    },
    SAMPLES: {
        "a22e847346ae09c349427c9c813ac3ce1c493ee893ad435448f1293ff9c65547",
        "0244c6fb95beb2e8379b463c2d2ec4ec421a5c03f56dd2f6cd5ae50ca9b431be",
    },
}
_PREVIOUS_DEFAULTS = {
    POEM_FILE: {"c0e6abd5d30aa51b0730fb3260ff36b545132b49803b5d98fce15f6ad8d50005"},
    "core/lisa.md": {
        "522d5ae7d5ba3d5fdfab5324e3a0cfc15166742f54f1e595e13472f99139008c",
        "a284acc1e8c307f7c74a097e5a1f04d1f56b5cad9f19067b89c4e5b051f46bea",
        "096a604ac983be86c10b7185754cd5db83e8f54a4a1a57c24321c8f4a1e02234",
        "424f5265c150c50fb322f4cf760805e2bcab6a68ca31eba7cef1b058860edfbd",
        "5314655e3770161f29b4bf287aaaeaef4d0fc45e0475b8bfe8fe51690a2bb391",
        "0712c26da3265757951441876a83066190fdb93f1767750037c95cbb765956c7",
        "cebc756b3f873400aedb9410954c01f9404739fcb14575964853218f21493ba0",
    },
    MASK_FILE: {
        "7d8f782bdc15805a95e8b3c483090d90c30e7bc772cdb5cde748819ae81218b3",
        "2ef11f60dcd86447f645feecbc83454b51a89149ed9cc82e6628f1ddf28d9ae1",
        "4726dd135865dd1554d9632d78126b1f4d03b1d6632fbeb4f12fc4fdca41dff5",
        "fd39a43ea8b2878905c3c1d34237aae303e1b6c35b9f31e6e981bc2bb16227bc",
        "e0fd4c9362ee20797c848d6b89fe8aca48020d488afcc16de424fcd89a7feae8",
        "ab6847f822e8e18ac0046ac075498dd487a38bb345c3e2cf28e0685f2a33c4d3",
    },
    "apples/format.md": {
        "d717d8038f915287f2ddf23f83990a8ef609ec9cffb2269d45bff87fbeddada1",
        "e9fbe15897ba447a62c0b2b329e8d4731542c50afa9c6702395409dd1696c5fa",
        "58c7771b7264dbafe0adbd9e8e80e23308f42076a12f2a96cc892be1a9b0789f",
        "d7b270f412c085636e7d10611376667becdb3c9215738fdb332fd34dc0d91ee5",
    },
    "apples/free.md": {
        "aa52b6bdbab181043a70242fc69cfa52b0fd079deb2bbbd9d389637143725b9d",
        "f9bcbd19e11675ba7d331fdcd5eb3e70b1e379f98a03515c81fc9f1e0510e1ab",
        "a49317937c876c817a32dbba8fa6380a4260a23071204443ed8a87a04f2f6cc3",
    },
    "apples/weather.md": {
        "0c4c7b1a0ecd5f7bc56c857752221b6a1d81a4ca8671f6b72178197b8faabf20",
        "41aabe78b4b42ee04326c2a9b574b8753abef6e584a6e2c9aa322f452570f047",
        "ecb824e8a45a17ea8caa152f7f1b0f0e925b89f9f0e78668ab2cfe9f9416e0bd",
        "bf056308c65859a8f2ca5fb922655e3d8e2cbe5ceb7af63cde845274cdb39bb0",
        "9785b017769eec67dd6642339e8d866905fcba1ee17c9d52a302f3d92afd8fc0",
    },
    "apples/reaction.md": {
        "c7d35b2422dad1d4b18332664d439d8561d4811e80de4fda3abaf60197467749",
        "55abdc07a2d57a90f2b62a51e69de3af59a221fea63a0696a6d92a02f12c3ad4",
        "76ea36906ffd128863702019357bee9534a2d7c15098edd615bb5ab4fdcecca2",
        "6c0771e92ad3a4bfdb5f4a50f6d97b30967d2388ceca6de19617d191a5dbcea9",
        "e7cab554753e7b33ae9f0a6792ac2f418cfb9f4dd51ddc752651e41950e04dc1",
        "50112235fdf5733fd9537292917e8bc6a7be7b1633f7b3700ebdfe751b78bc99",
    },
    CHOOSER: {
        "fbe8e3ff448a83a1227089c6e4ba5ecb3855e2db808070dbd00ec5238a6d7535",
        "5fbfc225aa988da02d3f2b5fe9a9fb101b0db18aab5686c28bd7af421e23a26a",
        "66b376aa3e63d9a333817e303aedb7eb8fe05a43177b9db23b6265d1a971b5f6",
        "ec004249da653bb2acaaad6bc3385f2ca42eeb405ca96fe117a8027c7eac93bb",
    },
    "apples/moods/artist.md": {"e1218de7b7ed8f16581ff683ad3f4004e84248bceb6757f59eeca7b84e55f948"},
    "apples/moods/romance.md": {"b15c184b021688e4d9254a9e854a7c561a0ab588394424655bb12a0a2a77ec1e"},
    "apples/moods/mischief.md": {"9116589b745176fef7f48d5fecf30ed7438763436c878b55d791615ef6ae59d8"},
    "apples/moods/isolation.md": {
        "1308b0beced02e7ed4f669d5a073142b457bd9e85d7968e97a11d81cf656f4af",
        "f6e52f7a9ae5ed8fb3d2ad44741f07bd85218d87c279445c1578b252dba466c8",
    },
    "apples/moods/happiness.md": {
        "f0b9c25e6c6799b12d6451b23c41486a9969c566c858cf1b6c37f40bcbc379ab",
        "169d166082e09f2223a672d3d7aef8ac68cdc31ede93ad8e82aee3bf73dd8b9a",
    },
    "apples/moods/pride.md": {"040485e7d80373695a3f340079ff9b6d3e82a3109f1802d935681e3bdb26b3a1"},
    "apples/moods/appetite.md": {"a08e1f03a9b95bb5e84e571113d596c601a02db103da0720ff6dbc8d77e048ff"},
    "apples/moods/faith.md": {
        "675e140fbb89980e20bd6e2f2383550dc759860a4cf412af78c215b5f3de848c",
        "bed6c2d13fea6c5bbc14297c63956b3192a3696f41bd951c444149ea5f03900f",
    },
    "apples/moods/holiday.md": {"439d7f353798be4e3f413d38484dbe18a6c96fc6a1c8f66de265f6d408a3b9cd"},
    "apples/moods/plain.md": {"35e65f628b15701aaf8dae89ba326ecae1f6db4621fdb422a6f836fee5e0cd5d"},
}


@lru_cache
def _source(path):
    return (PROMPTS / path).read_text("utf-8")


def _with_headings(text):
    """В старых снимках между репликами нет заголовков. Сохраняем правки редактора."""
    template = _source(EXAMPLES_FILE).strip().split("\n\n")
    entries = reference_lines(text)
    parts = []
    n = 0
    for block in template:
        if n == len(entries):
            break
        if block.startswith("## "):
            parts.append(block)
        else:
            parts.append(entries[n])
            n += 1
    return "\n\n".join(parts) + "\n"


def reference_lines(text):
    blocks = [block.strip() for block in text.strip().split("\n\n")]
    return [block for block in blocks if block and not block.startswith("## ")]


def reference_prompt(text):
    """В редакторе остаётся оригинал. Пояснения относятся к заголовкам, а не к репликам."""
    guidance = {
        "## Перед зеркалом. Наряды, стыд и самолюбование":
            "У записи «Нечего надеть» бери только интонацию. Её длину не повторяй.",
        "## Жажда близости и маленькие неприличия":
            "Только интонация. Оставь за пределами записи желания общения, заботы и прикосновений.",
        "## Художественные затеи":
            "В затеях с участием других людей бери только интонацию. Предметом затеи может стать сама вещь.",
        "## На волю, в гости, на чужую свадьбу":
            "Только интонация. Не переноси в свою запись мечты о встречах, гостях и совместных занятиях.",
    }
    guidance["## В гости, на чужую свадьбу"] = guidance["## На волю, в гости, на чужую свадьбу"]
    blocks = ["# Эталоны речи Лизы в яблоках"]
    for block in text.strip().replace("\r\n", "\n").split("\n\n"):
        line = paragraph(block)
        if line:
            blocks.append(line + "\n" + guidance[line] if line in guidance else line)
    return "\n\n".join(blocks)


class AppleEdition(Edition):
    """Снимок редактора с одним голосом. Импорт и Arena подчиняются тем же правилам."""

    # В старых снимках и экспортах студии такого поля ещё не было.
    mood_set: Literal["diary", "house", "letters"] = "diary"
    mood_tags: dict[str, list[str]]
    context_defaults: dict[str, list[str]] = Field(default_factory=initial_sources)
    library: Library = Field(default_factory=Library)

    _wartime: bool = PrivateAttr(default=False)

    def in_wartime(self):
        if self._wartime:
            return self
        prompts = {**self.prompts, "core/lisa.md": wartime.read(wartime.PERSONA),
                   DIALOGUE: wartime.DIALOGUE, GREETING: "Гречневая крупа. Откуда такая нежность?"}
        prompts.update({FILES[key]: value for key, value in wartime.SURROUNDINGS.items()})
        edition = self.model_copy(update={"prompts": prompts})
        edition._wartime = True
        return edition

    def defaults(self, mode):
        return self.context_defaults["free" if mode == "weather" else mode]

    def surroundings(self, sources):
        return {key: self.prompts[path].strip() for key, path in FILES.items() if key in sources}

    @property
    def moods(self):
        if self.mood_set == "letters":
            return MOODS
        if self.mood_set == "diary":
            return {k: (MOODS[k][0], hint, indices) for k, (hint, indices) in _DIARY_MOODS.items()}
        # Поздние добавления не должны менять запросы сохранённых версий.
        count = len(reference_lines(self.prompts[EXAMPLES_FILE]))
        if count == REFERENCE_COUNT:
            return _HOUSE_MOODS
        return {key: (name, hint, tuple(i for i in indices if i <= count))
                for key, (name, hint, indices) in _HOUSE_MOODS.items()}

    @property
    def variants(self):
        moods = self.moods
        return {data: key for data, key in VARIANTS.items() if key is None or key in moods}

    @property
    def hidden_speech(self):
        return {"advice", "dots", "dash", "emoji"} if self.mood_set == "letters" else {"advice"}

    def speech_rules(self, task, mask, *, dialogue=False):
        if task == "poem":
            return {}
        hidden = self.hidden_speech
        if dialogue or task in DIALOGUE_MODES:
            hidden = hidden | {"minimum", "maximum"}
        return {k: v for k, v in super().speech_rules(task, mask).items() if k not in hidden}

    @model_validator(mode="before")
    @classmethod
    def read_legacy(cls, data):
        # Дополняем старый снимок целиком. Удаление части нового комплекта — ошибка.
        if isinstance(data, dict) and isinstance(data.get("prompts"), dict):
            # Импорт и повтор старой версии не должны наследовать теги открытого черновика.
            if "mood_tags" not in data:
                keys = MOODS if data.get("mood_set") == "letters" else _HOUSE_MOODS
                data = {**data, "mood_tags": {k: list(DEFAULT_MOOD_TAGS[k]) for k in keys}}
            prompts = data["prompts"]
            # У старых версий не было отдельного выбора источников для мысли.
            defaults = data.get("context_defaults")
            if (THOUGHT_FILE not in prompts and isinstance(defaults, dict) and "thought" not in defaults):
                data = {**data, "context_defaults": {**defaults, "thought": list(DEFAULT_SOURCES["thought"])}}
            # В ранее опубликованной редакции заменяем только штатные строки.
            saved = prompts.get(GREETING)
            if isinstance(saved, str):
                current = _source(GREETING).splitlines()
                previous = list(zip(_LEGACY_GREETINGS, _PREVIOUS_GREETINGS))
                lines = saved.splitlines(keepends=True)
                for i, (old, new, line) in enumerate(zip(previous, current, lines)):
                    text = line.rstrip("\r\n")
                    if text in old and text != new:
                        lines[i] = new + line[len(text):]
                if (updated := "".join(lines)) != saved:
                    prompts = {**prompts, GREETING: updated}
                    data = {**data, "prompts": prompts}
            if not prompts.keys() & DIALOGUE_FILES.keys():
                prompts = {**prompts, **{path: _source(path) for path in DIALOGUE_FILES}}
                data = {**data, "prompts": prompts}
            extensions = (m.prompt for m in command_catalog.MODES.values()
                          if m.key not in {"free", "weather", "question", "poem"})
            for path in (POEM_FILE, *FILES.values(), QUESTION_FILE, *GROUP_FILES, *extensions):
                if path not in prompts:
                    prompts = {**prompts, path: _source(path)}
                    data = {**data, "prompts": prompts}
            if data.get("mood_set", "diary") == "diary" and not prompts.keys() & MOOD_LABELS.keys():
                return {**data, "prompts": {**prompts, **{path: _source(path) for path in _LEGACY_MOOD_PATHS}}}
        return data

    @model_validator(mode="after")
    def valid(self, info: ValidationInfo):
        paths = LABELS.keys() if self.mood_set == "letters" else _LEGACY_PATHS
        if self.masks.keys() != {MASK} or self.prompts.keys() != paths or self.temperatures.keys() - STEPS.keys():
            raise ValueError("Доступна только редакция «Лиза в яблоках».")
        if (self.context_defaults.keys() != DEFAULT_SOURCES.keys() or
                any(len(keys) != len(set(keys)) or set(keys) - SOURCES.keys()
                    for keys in self.context_defaults.values())):
            raise ValueError("Проверьте состав контекста каждой команды.")
        if not all(self.prompts[path].strip() for path in FILES.values()):
            raise ValueError("Заполните описание места.")
        if any(not self.prompts[path].strip() for path in GROUP_FILES):
            raise ValueError("Заполните инструкции публикации в беседу.")
        if any(not self.prompts[path].strip() for path in DIALOGUE_FILES):
            raise ValueError("Заполните тексты разговора.")
        first = next((s.strip() for s in self.prompts[GREETING].splitlines() if s.strip()), "")
        if not first.endswith("?"):
            raise ValueError("Первая реплика знакомства должна заканчиваться вопросом.")
        if not self.prompts[QUESTION_FILE].strip():
            raise ValueError("Заполните инструкцию для вопроса Лизы.")
        if not self.prompts[THOUGHT_FILE].strip():
            raise ValueError("Заполните инструкцию для мысли Лизы.")
        if not self.prompts[POEM_FILE].strip():
            raise ValueError("Заполните инструкцию для визуальной поэзии.")
        if any(not self.prompts[path].strip() for path in paths if path in MOOD_LABELS or path == LANGUAGE_FILE):
            raise ValueError("Заполните инструкции выбора, настроений и языка этой версии.")
        if self.mood_tags.keys() != self.moods.keys():
            raise ValueError("Нужны теги для каждой маски этой версии.")
        for key, tags in self.mood_tags.items():
            words = [tag.strip() for tag in tags]
            if not words or any(not word or not word.isprintable() or "," in word for word in words):
                raise ValueError(f"Проверьте теги для маски «{MOODS[key][0]}». Укажите слова через запятую.")
            self.mood_tags[key] = words
        m = self.masks[MASK]
        if not m.active or m.archived or m.auto or m.facets or m.text != self.prompts[MASK_FILE]:
            raise ValueError("Оставьте активной маску «Лиза в яблоках» без автовыбора.")
        if self.traits.keys() != TRAITS.keys() or any(not 1 <= x <= 5 for x in self.traits.values()):
            raise ValueError("Значения шкал должны быть от 1 до 5.")
        if any(x.mask != MASK or x.task != "reaction" for x in self.examples):
            raise ValueError("Примеры доступны для реакций Лизы.")
        corpus = self.prompts[EXAMPLES_FILE]
        count = len(reference_lines(corpus))
        if self.mood_set == "letters" and count != REFERENCE_COUNT:
            raise ValueError(f"Сохраните все {REFERENCE_COUNT} эталонных реплик, разделяя их пустыми строками.")
        if count not in (ORIGINAL_COUNT, REFERENCE_COUNT):
            raise ValueError(f"Сохраните {REFERENCE_COUNT} эталонных реплик или прежние {ORIGINAL_COUNT}, "
                             "разделяя их пустыми строками.")
        if not any(line.startswith("## ") for line in corpus.splitlines()):
            self.prompts[EXAMPLES_FILE] = _with_headings(corpus)
        for path in self.prompts.keys() & _PREVIOUS_DEFAULTS.keys():
            text = self.prompts[path].replace("\r\n", "\n").strip()
            if sha256(text.encode()).hexdigest() in _PREVIOUS_DEFAULTS[path]:
                self.prompts[path] = _source(path)
        if not (info.context or {}).get("historical"):
            for path in self.prompts.keys() & _PREVIOUS_ACTIVE_DEFAULTS.keys():
                text = self.prompts[path].replace("\r\n", "\n").strip()
                if sha256(text.encode()).hexdigest() in _PREVIOUS_ACTIVE_DEFAULTS[path]:
                    self.prompts[path] = _source(path)
        self.library.sync(self, self.prompts[EXAMPLES_FILE], self.prompts[SAMPLES])
        m.text = self.prompts[MASK_FILE]
        if m.description == "Лиза сама выбирает настроение и форму отклика.":
            m.description = DESCRIPTION
        check_speech(self.speech)
        check_speech(self._configured_speech("reaction", MASK))
        # Старые общие и локальные настройки позволяли требовать до 100 предложений.
        for rules in (self.speech, m.speech):
            if "minimum" in rules:
                rules["minimum"] = min(rules["minimum"], 2)
            if "maximum" in rules:
                rules["maximum"] = min(rules["maximum"], MAX_SENTENCES)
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

    def choices(self, exclude=None):
        # Один и тот же набор определяет подсказки и допустимые значения ответа.
        return {k: mood for k, mood in self.moods.items() if k != exclude}

    def chooser(self, mode, exclude=None, *, dialogue=False, sources=None):
        if self._wartime:
            return wartime.chooser(self.choices(exclude))
        enabled = BLOCKS if sources is None else sources
        choices = []
        for k, (name, hint, _) in self.choices(exclude).items():
            # В прежних редакциях «неволя» входила в теги самой «Тоски».
            tags = [t for t in self.mood_tags[k] if t.casefold() != "неволя" or "circumstances" in enabled]
            choices.append(f"{k} — {name}. {hint}." + (f" Теги — {', '.join(tags)}." if tags else ""))
        heading = "## Доступные маски\n"
        if dialogue or mode in DIALOGUE_MODES:
            instruction = self.prompts[DIALOGUE_CHOOSER].strip()
            if mode == "question":
                instruction += "\n\nЛиза заговорила первой. Выбери настроение для её вопроса вслух."
            elif mode == "thought":
                instruction += "\n\nЛиза сама делится короткой мыслью вслух. Выбери настроение для неё."
            return {"Выбор настроения": instruction,
                    "Доступные маски": heading + "\n".join(choices)}
        if self.mood_set == "letters":
            heading += ("Все настроения равноправны. Если подходят несколько, выбери по причине, "
                        "которая заставила Лизу взяться за перо. Один предмет может вызвать разные чувства.\n")
        return {"Выбор настроения": self.prompts[CHOOSER].strip(), "Режим": "## " + STEPS[mode][0],
                "Доступные маски": heading + "\n".join(choices)}

    def sections(self, task, mask=MASK, *, disposition="plain", dialogue=False, sources=None):
        moods = self.moods
        if mask not in self.available(task=task) or disposition not in moods:
            raise ValueError("Выберите действие Лизы.")
        if self._wartime:
            return wartime.sections(self, task, disposition, dialogue, REACTION_VOICE)
        parts = {"Личность Лизы": self.prompts["core/lisa.md"].strip(), "Маска": self.masks[MASK].text.strip()}
        # При генерации тексты блоков уже находятся в зафиксированном контексте обоих шагов.
        enabled = BLOCKS if sources is None else sources
        if sources is None:
            parts.update({BLOCKS[k]: v for k, v in self.surroundings(enabled).items()})
        parts["Названия мест"] = ("Не называй города, страны, учреждения, достопримечательности и другие "
                                  "конкретные места. Не выдавай адрес узнаваемым описанием. "
                                  "Даже если название встретилось в примере, оставь его за пределами реплики.")
        extras = self.library.selected("extra", enabled) if self.reaction.examples else []
        if self.reaction.traits:
            parts["Характер"] = "\n".join(filter(None, (v[3][self.traits[k]-1] for k, v in TRAITS.items())))
        if self.reaction.speech:
            parts["Речь"] = "\n".join(
                f"{SPEECH[k][0]} — " + (" · ".join(v) if isinstance(v, list) else str(v))
                for k, v in self.speech_rules(task, MASK, dialogue=dialogue).items() if v
            )
        if dialogue or task in DIALOGUE_MODES:
            # У разговора, вопроса и мысли общая интонация, но разные поводы заговорить.
            parts["Маска"] = self.prompts[DIALOGUE].strip()
            if LANGUAGE_FILE in self.prompts:
                parts[SHARED[LANGUAGE_FILE]] = self.prompts[LANGUAGE_FILE].strip()
            parts["Расположение духа"] = f"## {moods[disposition][0]}\n\n" + self.prompts[MOOD_FILES[disposition]]
            if self.reaction.examples:
                parts["Примеры"] = self.library.dialogue(self.prompts[SAMPLES], enabled)
                if extras:
                    parts["Дополнительные примеры"] = json.dumps(
                        [{"ситуация": use.cue, "реплика": line.text} for _, line, use in extras], ensure_ascii=False)
            if task == "thought":
                parts["Мысль Лизы"] = self.prompts[THOUGHT_FILE].strip()
                parts["Формат ответа"] = formatting.THOUGHT_FORMAT
                return {k: v for k, v in parts.items() if v}
            if task == "question":
                parts["Вопрос Лизы"] = self.prompts[QUESTION_FILE].strip()
                parts["Формат ответа"] = (
                    "Верни JSON с полями text (твоя прямая речь с одним коротким вопросом в конце) "
                    "и mood (твоё настроение). Последний знак в text — вопросительный знак «?»."
                )
                return {k: v for k, v in parts.items() if v}
            parts["Формат ответа"] = (
                "Повод для отклика — message. Учитывай history, reply и memories, когда они есть. "
                f"{REACTION_VOICE} "
                "Верни JSON с полями text (только твоя прямая речь) и mood (твоё настроение).")
            return {k: v for k, v in parts.items() if v}
        if task != "poem":
            if LANGUAGE_FILE in self.prompts:
                parts[SHARED[LANGUAGE_FILE]] = self.prompts[LANGUAGE_FILE].strip()
            parts["Формат ответа"] = self.prompts["apples/format.md"].strip()
        name = moods[disposition][0]
        parts["Расположение духа"] = f"## {name}\n\n" + self.prompts[MOOD_FILES[disposition]].strip()
        instruction = self.prompts[STEPS[task][1]].strip()
        if task == "poem":
            # В миниатюре пустые строки значимы. Дневниковый разбор эталонов их уничтожит.
            parts["Визуальная поэзия"] = instruction
            examples = self.library.selected("poem", enabled)
            if examples:
                parts["Примеры"] = "\n\n".join(line.text for _, line, _ in examples)
            parts["Формат ответа"] = (
                "Верни только JSON с полями text (произведение без заголовка, пояснений и разметки) "
                "и mood (твоё состояние к концу миниатюры). В строке text передай переносы через \\n, "
                "точно сохрани пробелы и пустые строки."
            )
            return {k: v for k, v in parts.items() if v}
        if task in ("free", "weather"):
            instruction += (
                "\n\nУчитывай только переданные сведения об окружении. "
                "В time могут быть дата, часы и свет за окном. "
                "Тебе достаточно одной подробности. Можешь вовсе не упоминать своё окружение."
            )
        # Общие границы остаются и в авторских редакциях отдельных инструкций.
        parts["Задача"] = (
            f"Текущая задача\n\n{instruction}\n\n"
            "Если есть day_part, это часть суток в Саду. Обычно оставь её за кадром. "
            "Если время важно, у тебя есть только сегодня. Утром можно предвкушать вечер, "
            "вечером вспоминать утро. О том, что ещё впереди, не пиши как о случившемся. "
            "Свободно говори о сезонах. Уместны «сегодня», «сейчас», «опять», «давно», «целую вечность», "
            "«весь день», когда так чувствуется. Не начинай ими каждую запись. "
            "Даже вслед за читателем или эталоном не называй часы, минуты, точные сроки, даты, "
            "месяцы и дни недели. Обходись без «вчера», «завтра» и привязок к другим дням.\n\n"
            "Пиши от себя, без прямого обращения к читателю, советов, цитат и пересказа. "
            "В твоих желаниях нет встреч, взаимодействия с людьми и телесной близости. "
            "Из примеров с такими желаниями или мечтами о чужой заботе бери только интонацию. "
            "Один абзац без переносов строк. Обычная запись — одно предложение, иногда два, изредка три. "
            "Верни только JSON с полями text и mood."
        )
        if task == "reaction" and extras:
            parts["Примеры"] = "Дополнительные образцы стиля\n" + json.dumps(
                [{"ситуация": use.cue, "реплика": paragraph(line.text)} for _, line, use in extras], ensure_ascii=False)
        corpus, favorites = self.library.diary(self.prompts[EXAMPLES_FILE], disposition, enabled)
        if corpus:
            parts["Эталоны речи"] = reference_prompt(corpus)
        if favorites:
            parts["Избранные эталоны"] = (
                "Эти записи особенно близки по интонации. Послушай, о чём ты умолчала и где остановилась. "
                "Оговорки о желаниях, времени и длине действуют и здесь.\n\n"
                + "\n\n".join(favorites)
            )
        return {k: v for k, v in parts.items() if v}


def baseline():
    prompts = {path: _source(path) for path in LABELS}
    mask = Persona(name="Лиза в яблоках", text=prompts[MASK_FILE], description=DESCRIPTION)
    return AppleEdition(prompts=prompts, temperatures={}, masks={MASK: mask}, mood_set="letters")


def load_project(path=PUBLICATION):
    return AppleEdition.model_validate_json(path.read_bytes()) if path.exists() else baseline()


@lru_cache
def published():
    return load_project()


def validate_prompts():
    if not all(_source(path).strip() for path in (WAR_FILE, WAR_CHOICE, WAR_EXAMPLES)):
        raise ValueError("Нужны правила /news.")
    war_files = (wartime.PERSONA, wartime.EXAMPLES, wartime.QUESTION)
    if not all(map(wartime.read, war_files)) or set(wartime.HINTS) != set(MOODS):
        raise ValueError("Неполные инструкции военного положения.")
    first = _source(GROUP_FIRST).strip()
    if not first or len(first) > 4000:
        raise ValueError("Для знакомства с группой нужна одна реплика.")
    samples = reference_lines(_source(EXAMPLES_FILE))
    if len(samples) != REFERENCE_COUNT or len(set(samples)) != REFERENCE_COUNT:
        raise ValueError(f"Нужны все {REFERENCE_COUNT} эталонных реплик без повторов")
    baseline()
    published()


@lru_cache(maxsize=32)
def _choice_schema(choices):
    return TypeAdapter(create_model("LisaChoice", mask=(Literal[choices], ...), __config__=ConfigDict(extra="forbid")))


def choice_schema(edition, exclude=None):
    return _choice_schema(tuple(edition.choices(exclude)))


def active_edition():
    from .. import model_context

    edition = getattr(model_context.experiment.get(), "edition", None)
    if isinstance(edition, AppleEdition):
        return edition
    return published().in_wartime() if lisa_mode.current() else published()


def prepare_input(mode, text, context, returning, dialogue, day_part, weather):
    group_history = returning == "group" and context and context.get("history")
    if mode not in MODES or (mode == "reaction") != bool(text.strip() or group_history):
        raise ValueError("Для реакции нужна одна запись")
    task = command_catalog.MODES[mode].task if mode != "reaction" else "lisa_dialogue"
    if context is not None:
        if mode in ("free", "weather") and (mode == "weather") != ("weather" in context):
            raise ValueError("Проверь контекст записи")
        data = dict(context)
        if mode == "reaction":
            task = "lisa_dialogue"
            dialogue = data
            if text:
                data["message"] = text
    else:
        # Обычные сообщения, стихи и повторы записей из прежних редакций.
        if (mode == "weather") != (weather is not None):
            raise ValueError("Проверь погоду для выбранного режима")
        if day_part not in garden_time.PARTS:
            raise ValueError("Проверь часть суток в Саду")
        data = {"day_part": day_part}
        if mode == "reaction":
            task = "lisa_dialogue" if dialogue is not None else "lisa_reaction"
            if dialogue is not None:
                data.update({k: dialogue[k] for k in ("history", "memories", "reply") if k in dialogue})
            data["message"] = text
        elif mode == "weather":
            fields = ("season", *WEATHER_FIELDS)
            conditions = {k: weather[k] for k in fields if k in weather}
            if "is_day" in weather:
                conditions["light"] = "светло" if weather["is_day"] else "темно"
            data["weather"] = conditions
    return task, data, dialogue


async def generate(mode: str, *, day_part: str | None = None, text: str = "", weather: dict | None = None,
                   context: dict | None = None, dialogue: dict | None = None,
                   exclude=None, chosen=None, on_choice=None, returning=None) -> dict:
    from .. import llm, model_context

    task, data, dialogue = prepare_input(mode, text, context, returning, dialogue, day_part, weather)
    active = model_context.experiment.get()
    studio = active if isinstance(getattr(active, "edition", None), AppleEdition) else None
    edition = active_edition()
    sources = data if context is not None else None

    async def call(step, sections, temperature, **kwargs):
        if returning == "group":
            sections["Авторы"] = authors.RULE
        if studio:
            studio.apple_mode, studio.apple_sections = mode, sections
        return await llm.generate_json(step, [
            {"role": "system", "content": "\n\n".join(sections.values())},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ], temperature=temperature, **kwargs)

    # Лаборатория сначала снимает вход, а выбор делает отдельно в каждом варианте.
    if studio and studio.prepare_only:
        chosen = "plain"
    if not chosen:
        choice = await call(CHOOSE_TASK, edition.chooser(mode, exclude, dialogue=dialogue is not None, sources=sources),
                            1.0, schema=choice_schema(edition, exclude))
        chosen = choice["mask"]
        if on_choice:
            on_choice(chosen)
    if studio:
        studio.turn.update(disposition=chosen, dispositionName=edition.moods[chosen][0])
    sections = edition.sections(mode, disposition=chosen, dialogue=dialogue is not None, sources=sources)
    if mode != "poem":
        direct = task == "lisa_dialogue" and not returning
        sections["Оформление"] = formatting.instruction("plain" if mode == "reaction" and not direct else mode)
    constraints = {}
    if returning:
        instruction = (PROMPTS / "apples/return.md").read_text("utf-8")
        constraints["schema"] = llm.SCHEMAS["lisa_plain"]
        if returning == "group":
            from ..llm_schema import GROUP_SCHEMAS
            constraints["schema"] = GROUP_SCHEMAS["return"]
            instruction += " Обратись сразу ко всей компании без выбора адресата. До 300 знаков."
        sections = {**sections, "Возвращение": instruction}
    result = await call(task, sections, edition.temperature(mode, MASK, 0.85), **constraints)
    return {**result, "mask": chosen}


if __name__ == "__main__":
    validate_prompts()
