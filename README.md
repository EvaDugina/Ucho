# Яблонная

Стадия: **POC B**

Личный Telegram-дневник с голосом Лизы. Записи сохраняются до анализа.
Лиза замечает повторяющиеся обстоятельства, изменения и исключения в разные дни.

## Команды владельца

- Пришлите обычный текст. Он начнёт запись или продолжит текущий разговор.
- `/mirror` собирает развёрнутый разбор всего дневника своими словами.
- `/ask [тема или затравка]` вызывает вопрос.
- По `/telo` Лиза передаёт чувство из последней собственной записи владельца коротким кадром дома или сада.
- `/miniature` вызывает одну новую реплику Лизы «Миниатюра». Следующее напоминание придёт по расписанию.
- `/pebble`, `/help`, `/start` и `/leta` доступны в меню.

По воскресеньям в 10:00 МСК приходит до трёх наблюдений с опорой на разные дни.
Если содержательных связей за неделю нет, Лиза присылает короткую реплику «Миниатюра».
Такие реплики также приходят раз в 4–7 дней в 19:00 МСК, кроме воскресенья.
Маска получает только недавние собственные реплики. Импорта личных данных
других пользователей из прежней версии нет.

Неизвестная slash-команда отвечает ссылкой на `/help` и не анализируется.

## Хранилище

```text
vault/
├── users/<uid>/
│   ├── 00_raw/sessions/*.{jsonl,md}
│   ├── 01_mood/current.md
│   ├── 01_mood/events/YYYY-MM.jsonl
│   ├── 02_personality/deltas.json
│   ├── 02_personality/about/current.md
│   ├── 02_personality/about/versions/*.md
│   ├── 02_personality/diary/*.json
│   ├── _diary_delivery.json
│   ├── _session.json
│   └── _state.json
└── .ucho/
    └── log.md
```

`00_raw/sessions/*.jsonl` — единственный источник истины переписки. Рядом с каждым
JSONL автоматически создаётся читаемая Markdown-страница для Obsidian. Бот
пересоздаёт её из JSONL после новой записи и при старте, поэтому правки страницы
будут перезаписаны. `_session.json` нужен
для восстановления незавершённых записей. В `_state.json` хранится номер вопроса.
Дата следующей реплики и результат отправки записываются в `_diary_delivery.json`.
Имена пары файлов имеют вид `YYYYMMDDTHHMMSS_<uuid>.jsonl` и
`YYYYMMDDTHHMMSS_<uuid>.md`, поэтому разговоры сортируются по времени начала.

## Быстрый старт

Нужны Docker Engine и Docker Compose.

```powershell
Copy-Item .env.example .env
```

Заполните минимум:

```dotenv
TELEGRAM_BOT_TOKEN=...
OWNER_TELEGRAM_ID=...
AITUNNEL_API_KEY=...
VAULT_HOST_PATH=C:/path/to/UchoVault
BACKUP_HOST_PATH=C:/path/to/UchoBackups
```

Если задан `OPENROUTER_API_KEY`, он используется вместо AITunnel.
Рассылками дневника управляет существующий флаг `BACKGROUND_JOBS_ENABLED`.
Старые даты автоматических вопросов при обновлении игнорируются.

```powershell
docker compose up -d --build bot
docker compose logs -f bot
```

Исходники копируются в image, поэтому после правок нужен `--build`.

## Резервные копии

Рабочие файлы постоянно находятся в `VAULT_HOST_PATH` на хосте и доступны
Obsidian как обычная папка. Git-репозитория данных бот не создаёт.
Готовые снимки пишутся в отдельный `BACKUP_HOST_PATH`: при старте, если за
текущую неделю копии нет, и раз в неделю в `BACKUP_WEEKDAY` и `BACKUP_HOUR`
по `DAILY_TZ`. По умолчанию это понедельник в 03:00. Хранятся не более четырёх
последних снимков всей папки, то есть не более четырёх копий каждого пользователя;
после успешной новой копии самая старая удаляется. Без явного пути Compose
использует `../UchoBackups`.
В копию не попадают `.git`, `.obsidian`, ключи и временные файлы.

Создать снимок вручную и проверить его:

```powershell
docker compose run --rm bot python -m bot.backup create /vault /backups --keep 4
docker compose run --rm bot python -m bot.backup verify "/backups/<имя-снимка>"
```

Восстановление делает копию в новый пустой каталог. Остановите бота, проверьте
снимок, затем смонтируйте на хосте отдельный каталог назначения как
`/restore-parent` и выполните команду ниже. После сверки укажите восстановленную
папку в `VAULT_HOST_PATH`. Перед запуском бота выполните шаг очистки ниже.

```powershell
docker compose run --rm -v "C:/path/to/restore-parent:/restore-parent" bot python -m bot.backup restore "/backups/<имя-снимка>" /restore-parent/ucho-restored
```

При остановленном боте выполните на актуальном образе:

```powershell
docker compose run --rm --no-deps bot python -m deploy.remove_legacy_library
docker compose up -d bot
```

Шаг удаляет `books/` только из рабочей копии. Скрипты выпуска выполняют его автоматически.

## Тесты и проверки

Всё исполняется только в Docker.

```powershell
docker compose build bot
docker compose run --rm -e VAULT_PATH=/tmp/ucho-test bot pytest
docker compose run --rm -e VAULT_PATH=/tmp/ucho-smoke bot pytest tests/smoke
docker compose run --rm bot ruff check bot deploy tests
docker run --rm -v "${PWD}:/repo" zricethezav/gitleaks:latest detect --source=/repo
```

## Деплой

Серверные скрипты находятся в `deploy/`. Основной путь:

```bash
./deploy/deploy.sh
```

Параметры репозитория, ветки, app/vault каталогов и отключение отдельных шагов
описаны в [deploy/README.md](deploy/README.md).

## Приватность и безопасность

- Владелец инфраструктуры имеет доступ к vault.
- Принятый текст передаётся настроенному внешнему LLM-провайдеру.
- Незнакомые пользователи игнорируются middleware.
- Дневник открывается только в личном чате владельца.
- В разговоре Лиза использует solar, lunar или «Наблюдательницу» и говорит о себе в женском роде, обращаясь к
  собеседнику на «ты», без титулов. Художественная биография не приписывается пользователю.
- Маску предлагает нейросеть, обычная смена разрешена после трёх отправленных
  реплик. `/mirror` связывает накопленный профиль с наблюдениями разных дней и пересказывает выводы своими словами.
- Назначение каждого промпта описано в [каталоге промптов](prompts/README.md).
- `.env`, ключи и runtime-логи не коммитятся.
- `/leta` очищает только активный каталог текущего пользователя; старые
  резервные снимки остаются до ротации.

Подробные требования и устройство: [.docs/functionality.md](.docs/functionality.md)
и [.docs/technical.md](.docs/technical.md).
