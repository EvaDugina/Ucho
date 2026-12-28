ARG PYTHON_BASE_IMAGE=mirror.gcr.io/library/python:3.12-slim
FROM ${PYTHON_BASE_IMAGE}

WORKDIR /app

# Все прямые и транзитивные зависимости устанавливаем из одного снимка.
COPY requirements-base.txt requirements.txt requirements-dev.txt requirements-lock.txt ./
RUN pip install --no-cache-dir -r requirements-lock.txt -r requirements-base.txt \
        -r requirements.txt -r requirements-dev.txt && pip check
# Каталоги для новых именованных томов. Права существующих bind mounts
# подготавливаются до переключения, без автоматического chown архива.
RUN groupadd --gid 10001 ucho && useradd --uid 10001 --gid 10001 --create-home ucho \
    && install -d -o ucho -g ucho -m 0700 /group-keys /vault /backups /app/.logs /studio-keys /drafts /history
ENV PYTHONDONTWRITEBYTECODE=1
COPY bot/ ./bot/
COPY prompts/ ./prompts/
RUN python -m bot.services.apples
COPY deploy/ ./deploy/
# Windows checkout может отдать shell-файлы с CRLF; runtime и deploy-тесты
# выполняются в Linux-контейнере и должны получать исполняемый LF-текст.
RUN sed -i 's/\r$//' deploy/*.sh
COPY tests/ ./tests/
COPY pytest.ini ruff.toml ./

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ARG UCHO_VERSION
ENV UCHO_VERSION=${UCHO_VERSION}

LABEL org.ucho.recovery="3"
USER 10001:10001
CMD ["python", "-m", "bot.main"]
