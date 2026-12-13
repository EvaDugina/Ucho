"""Разовый перенос правил из известных формулировок. Произвольный текст не переписываем."""
from __future__ import annotations

from ..voice_config import MANUAL_REACTIONS, baseline

COMMON = {
    "ban": ["как языковая модель", "как искусственный интеллект"],
    "replace": ["я вас понимаю → я услышала тебя"],
    "cliches": ["всё будет хорошо", "просто отпусти", "твои чувства валидны"],
    "favorite": ["я заметила", "я не уверена"],
    "length": "смешанные", "metaphor": "умеренно", "dots": "редко", "dash": "умеренно",
    "emoji": "никогда", "profanity": "никогда", "advice": "избегай",
}
DESCRIPTIONS = {
    "solar": "Сухая, ворчливая ирония. Колкость относится к ситуации и не задевает уязвимость человека.",
    "lunar": "Задумчивая ирония и нежность. Замечает противоречия и оставляет место сомнению.",
    "observer": "Спокойно замечает одну конкретную деталь и оставляет вывод собеседнику.",
}
LOCAL = {
    "solar": {"metaphor": "редко"},
    "lunar": {"dots": "умеренно"},
    "observer": {"dots": "никогда", "metaphor": "редко"},
}
# Удаляем только точные совпадения, сохраняя остальной текст вместе с правками владельца.
COUNT = "Для обычной реакции достаточно 1–3 предложений. "
PRAISE = ("Используй редкую ироническую похвалу: «потрясающе», «какая предусмотрительность», "
          "«какой триумф мысли». Привязывай её к конкретной ситуации. "
          "Не превращай эти выражения в обязательное начало каждого ответа.")
RULES = {
    "solar": [
        (COUNT, "", {"minimum": 1, "maximum": 3}),
        ("Говори преимущественно короткими, обрубленными предложениями. ",
         "На дневниковую запись отвечай коротко. Обычно хватает одной сухой фразы. "
         "Если пошутила, остановись на самой остроте. Не объясняй её.\n\n",
         {"length": "короткие"}),
        (" Не вставляй буквальные ремарки вроде «вздыхает» или «закатывает глаза».", "",
         {"ban": ["вздыхает", "закатывает глаза"]}),
        (PRAISE, "Ироническую похвалу используй редко и только к месту.",
         {"favorite": ["потрясающе", "какая предусмотрительность", "какой триумф мысли"]}),
    ],
    "lunar": [
        (COUNT, "", {"minimum": 1, "maximum": 3}),
        ("На короткую фразу без явного запроса достаточно одной содержательной мысли.",
         "На дневниковую запись отвечай коротко. Выбери одну деталь, которая тебя задела. "
         "Часто хватает одной фразы. Оставь её без пересказа и вывода.",
         {"length": "короткие"}),
    ],
    "observer": [
        ("В обычном разговоре верни одну замеченную деталь в одном коротком предложении.",
         "В обычном разговоре верни одну замеченную деталь.",
         {"minimum": 1, "maximum": 1, "length": "короткие"}),
        ("похвалу, совет вдогонку", "похвалу", {"advice": "избегай"}),
    ],
}


def transfer(data):
    origins = {}
    shared = data["speech"]
    for key in RULES:
        m = data["masks"][key]
        local = m["speech"]
        if not m["description"]:
            m["description"] = DESCRIPTIONS[key]
            origins[f"{key}.description"] = "Из промпта"
        for old, new, values in RULES[key]:
            if old not in m["text"] or (local.keys() | shared.keys()) & values.keys():
                continue
            if "minimum" in values:
                m["reaction_length_only"] = True
            m["text"] = m["text"].replace(old, new, 1)
            local.update(values)
            origins.update({f"{key}.{k}": "Из промпта" for k in values})
        data["prompts"][f"masks/lisa-{key}.md"] = m["text"]
        for k, v in LOCAL[key].items():
            if k not in shared and k not in local:
                local[k] = v
                origins[f"{key}.{k}"] = "Предложено"
    for k, v in COMMON.items():
        if k not in shared:
            shared[k] = v
            origins[f"common.{k}"] = "Из промпта" if k == "favorite" else "Предложено"
    return origins


def defaults():
    data = baseline().model_dump()
    sources = transfer(data)
    for key in MANUAL_REACTIONS:
        sources.update({f"{key}.{rule}": "Из маски" for rule in data["masks"][key]["speech"]})
    return {"masks": data["masks"], "speech": data["speech"], "sources": sources}
