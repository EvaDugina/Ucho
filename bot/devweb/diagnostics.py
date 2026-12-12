"""Проверяемые признаки речи. Стиль и уместность оценивает владелец."""
import re

SENTENCES = re.compile(r"[^.!?…？]+(?:[.!?…？]+|$)")
MARKS = {"dots": r"…|\.{3}", "dash": r"[—–]|\s-\s", "emoji": r"[☀-➿\U0001F300-\U0001FAFF]",
         "profanity": r"(?i)\b(?:хуй|бля(?:ть|дь)|пизд\w*|ебать)\b"}


def check(text, task, rules, raw=None):
    issues = []
    original = text if raw is None else raw
    questions = len(re.findall("[?？]", original))
    if task == "ask" and questions != 1:
        issues.append("В /ask нужен ровно один вопрос")
    if task == "reaction" and questions:
        issues.append("Встречный вопрос в исходной реакции")
    if raw is not None and raw.strip() != text:
        issues.append("Текст изменён при проверке")
    count = sum(bool(s.strip()) for s in SENTENCES.findall(text))
    if not rules.get("minimum", 1) <= count <= rules.get("maximum", 10000):
        issues.append("Количество предложений вне диапазона")
    for key in ("ban", "replace", "cliches"):
        for line in rules.get(key, []):
            word = line.partition("→")[0].strip()
            if word and word.casefold() in text.casefold():
                issues.append("Запрещённое выражение — " + word)
    for key, pattern in MARKS.items():
        if rules.get(key) == "никогда" and re.search(pattern, text):
            issues.append("Ограничение речи — " + {"dash": "тире", "dots": "многоточие",
                          "emoji": "эмодзи", "profanity": "ненормативная лексика"}[key])
    return {"issues": issues, "sentences": count, "words": len(text.split())}
