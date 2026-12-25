import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_PROXY_URL = (os.getenv("TELEGRAM_PROXY_URL") or "").strip()

_AITUNNEL_BASE_URL = "https://api.aitunnel.ru/v1"
_AITUNNEL_PRIMARY_MODEL = "gemini-3.8-flash"
_AITUNNEL_FALLBACK_MODELS = ("gemini-3.7-flash",)

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_OPENROUTER_PRIMARY_MODEL = "google/gemini-3.8-flash"
_OPENROUTER_FALLBACK_MODELS = ("google/gemini-3.7-flash",)


def _aitunnel_base_url(value: str | None) -> str:
    v = (value or _AITUNNEL_BASE_URL).strip().rstrip("/")
    if v != _AITUNNEL_BASE_URL:
        raise RuntimeError("AITUNNEL_BASE_URL must be https://api.aitunnel.ru/v1")
    return v


def _openrouter_base_url(value: str | None) -> str:
    v = (value or _OPENROUTER_BASE_URL).strip().rstrip("/")
    if not v:
        raise RuntimeError("OPENROUTER_BASE_URL must not be empty")
    return v


def _aitunnel_model_id(model: str) -> str:
    m = (model or "").strip()
    if not m or "/" in m:
        raise RuntimeError(f"LLM model must be an AITunnel model id without provider prefix: {model!r}")
    return m


def _openrouter_model_id(model: str) -> str:
    m = (model or "").strip()
    if not m:
        raise RuntimeError(f"OpenRouter model id must not be empty: {model!r}")
    return m


def _model_id(model: str, provider: str) -> str:
    if provider == "openrouter":
        return _openrouter_model_id(model)
    return _aitunnel_model_id(model)


def _aitunnel_api_key(*, required: bool = True) -> str:
    key = (os.getenv("AITUNNEL_API_KEY") or "").strip()
    if required and not key:
        raise RuntimeError("AITUNNEL_API_KEY is required for AITunnel")
    return key


def _model_from_env(
    value: str | None,
    default: str = _AITUNNEL_PRIMARY_MODEL,
    *,
    provider: str = "aitunnel",
) -> str:
    v = (value or "").strip()
    return _model_id(v or default, provider)


def _parse_model_list(
    value: str | None,
    default: tuple[str, ...] = (),
    *,
    provider: str = "aitunnel",
) -> tuple[str, ...]:
    if value is None:
        return default
    models = tuple(
        _model_id(m, provider)
        for m in (part.strip() for part in value.replace(";", ",").split(","))
        if m
    )
    return models if models else default


OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
_USE_OPENROUTER = bool(OPENROUTER_API_KEY)

AITUNNEL_BASE_URL = _aitunnel_base_url(None if _USE_OPENROUTER else os.getenv("AITUNNEL_BASE_URL"))
OPENROUTER_BASE_URL = _openrouter_base_url(os.getenv("OPENROUTER_BASE_URL"))
# Веб-редактор и локальные команды можно открыть до подключения модели.
AITUNNEL_API_KEY = _aitunnel_api_key(required=not _USE_OPENROUTER and os.getenv("UCHO_DEV_WEB") != "1")

LLM_PROVIDER_NAME = "OpenRouter" if _USE_OPENROUTER else "AITunnel"
LLM_BASE_URL = OPENROUTER_BASE_URL if _USE_OPENROUTER else AITUNNEL_BASE_URL
LLM_API_KEY = OPENROUTER_API_KEY if _USE_OPENROUTER else AITUNNEL_API_KEY
_MODEL_PROVIDER = "openrouter" if _USE_OPENROUTER else "aitunnel"
_MODEL_DEFAULT = _OPENROUTER_PRIMARY_MODEL if _USE_OPENROUTER else _AITUNNEL_PRIMARY_MODEL
_MODEL_FALLBACKS = _OPENROUTER_FALLBACK_MODELS if _USE_OPENROUTER else _AITUNNEL_FALLBACK_MODELS


def _model_env(name: str) -> str | None:
    prefix = "OPENROUTER_MODEL" if _USE_OPENROUTER else "LLM_MODEL"
    return os.getenv(f"{prefix}_{name}")


def _fallback_env(name: str) -> str | None:
    if _USE_OPENROUTER:
        return os.getenv(f"OPENROUTER_FALLBACK_{name}")
    return os.getenv(f"LLM_FALLBACK_{name}")


def _openrouter_headers() -> dict[str, str]:
    if not _USE_OPENROUTER:
        return {}
    out: dict[str, str] = {}
    referer = (os.getenv("OPENROUTER_HTTP_REFERER") or "").strip()
    title = (os.getenv("OPENROUTER_APP_TITLE") or "").strip()
    if referer:
        out["HTTP-Referer"] = referer
    if title:
        out["X-OpenRouter-Title"] = title
    return out


LLM_DEFAULT_HEADERS = _openrouter_headers()

LLM_MODEL_DEFAULT = _model_from_env(
    _model_env("DEFAULT"),
    _MODEL_DEFAULT,
    provider=_MODEL_PROVIDER,
)
LLM_MODEL_FALLBACKS = _parse_model_list(
    _model_env("FALLBACKS"),
    _MODEL_FALLBACKS,
    provider=_MODEL_PROVIDER,
)

LLM_MODEL_PROCESS = _model_from_env(_model_env("PROCESS"), LLM_MODEL_DEFAULT, provider=_MODEL_PROVIDER)
LLM_MODEL_MOOD = _model_from_env(_model_env("MOOD"), LLM_MODEL_DEFAULT, provider=_MODEL_PROVIDER)
LLM_MODEL_ASK = _model_from_env(_model_env("ASK"), LLM_MODEL_DEFAULT, provider=_MODEL_PROVIDER)
LLM_MODEL_ABOUT = _model_from_env(_model_env("ABOUT"), LLM_MODEL_DEFAULT, provider=_MODEL_PROVIDER)

LLM_FALLBACK_PROCESS = _parse_model_list(_fallback_env("PROCESS"), LLM_MODEL_FALLBACKS, provider=_MODEL_PROVIDER)
LLM_FALLBACK_MOOD = _parse_model_list(_fallback_env("MOOD"), LLM_MODEL_FALLBACKS, provider=_MODEL_PROVIDER)
LLM_FALLBACK_ASK = _parse_model_list(_fallback_env("ASK"), LLM_MODEL_FALLBACKS, provider=_MODEL_PROVIDER)
LLM_FALLBACK_ABOUT = _parse_model_list(_fallback_env("ABOUT"), LLM_MODEL_FALLBACKS, provider=_MODEL_PROVIDER)

# Таймаут одного LLM-вызова (сек). Без него openai-sdk ждёт ~600 c — при
# зависшем/недоступном provider бот висел бы минутами. По истечении —
# APITimeoutError, хэндлер ловит и отвечает общим сообщением.
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "90"))
# Анти-DoS/анти-спам на внешний LLM: минимальный интервал (сек) между
# LLM-операциями одного пользователя. Вместе с single-flight (1 активный вызов
# на пользователя) не даёт одному гостю спамом запросов занять весь контур.
LLM_COOLDOWN_SEC = max(0.0, float(os.getenv("LLM_COOLDOWN_SEC", "4")))
LLM_PUBLIC_CONCURRENCY = max(1, int(os.getenv("LLM_PUBLIC_CONCURRENCY", "4")))
LLM_PUBLIC_CALLS_PER_MINUTE = max(1, int(os.getenv("LLM_PUBLIC_CALLS_PER_MINUTE", "60")))

OWNER_TELEGRAM_ID = int(os.environ["OWNER_TELEGRAM_ID"])

# Dev/prod режим. DEBUG=true оставляет ручной Telegram-путь рабочим, но по
# умолчанию выключает фоновые задачи и startup recovery.
DEBUG = _env_bool("DEBUG", False)
TELEGRAM_MINIMAL = _env_bool("TELEGRAM_MINIMAL", True) and not _env_bool("UCHO_DEV_WEB")
# У единственной Лизы нет фоновых рассылок и индексации, включая старые конфигурации.
BACKGROUND_JOBS_ENABLED = False
GROUPS_ENABLED = _env_bool("GROUPS_ENABLED", not DEBUG)
GROUP_JOBS_ENABLED = _env_bool("GROUP_JOBS_ENABLED", GROUPS_ENABLED) and GROUPS_ENABLED
GROUP_KEYS_PATH = Path(os.getenv("GROUP_KEYS_PATH", "/group-keys"))
# Общий консервативный бюджет в байтах для обоих запросов, с запасом под ответ.
GROUP_CONTEXT_BYTES = int(os.getenv("GROUP_CONTEXT_BYTES", "262144"))
STARTUP_RECOVERY_ENABLED = _env_bool("STARTUP_RECOVERY_ENABLED", not DEBUG)

# Уровень логирования (stderr/docker logs). Из env, чтобы поднять до DEBUG без
# пересборки образа. Невалидное значение → INFO (см. main.py).
# В отладочных логах сторонних клиентов могут оказаться персональные данные.
# Диагностика формата LLM записывает только метаданные вызова.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Зона времени журнала и резервных копий. Расписание дневника фиксировано по МСК.
DAILY_TZ = os.getenv("DAILY_TZ", "Europe/Moscow")
VAULT_PATH = Path(os.getenv("VAULT_PATH", "/vault"))
BACKUP_PATH = Path(os.getenv("BACKUP_PATH", "/backups"))
BACKUP_ENABLED = _env_bool("BACKUP_ENABLED", not DEBUG)
BACKUP_WEEKDAY = os.getenv("BACKUP_WEEKDAY", "mon")
BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", "3"))
BACKUP_KEEP = min(4, int(os.getenv("BACKUP_KEEP", "4")))

# Темы используются только для навигации `/ask` и metadata raw-события.
DOMAINS = (
    "ethics",
    "aesthetics",
    "politics",
    "everyday",
    "relationships",
    "identity",
    "mortality",
    "nationality",
    "knowledge",
    "work",
)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Служебная папка внутри vault: технический лог и состояние служебных уведомлений.
META_DIR = VAULT_PATH / ".ucho"
LOG_PATH = META_DIR / "log.md"
