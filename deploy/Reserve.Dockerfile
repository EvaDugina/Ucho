# Основа взята из проверенной ревизии. Переносим только аварийный вход,
# права, доставку, валидацию состояния и тесты этих изменений.
ARG BASE=ucho-base:ae89d93ab4335a9084511da14146b69d217af233
FROM ${BASE}
ARG SAFE_TREE
ENV UCHO_VERSION=reserve-${SAFE_TREE}
LABEL org.ucho.recovery="3" \
      org.ucho.reserve="ae89d93ab4335a9084511da14146b69d217af233" \
      org.ucho.overlay="${SAFE_TREE}"
COPY bot/main.py bot/
COPY bot/owner/dashboard.py bot/owner/service.py bot/owner/
COPY bot/repositories/request_state.py bot/repositories/
COPY bot/services/private_delivery.py bot/services/
COPY deploy/check_rollback.py deploy/check_storage.py deploy/
COPY tests/test_rollback_guard.py tests/test_reserve.py tests/
CMD ["python", "-m", "bot.main", "--reserve"]
