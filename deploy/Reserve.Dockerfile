# Основа взята из проверенной ревизии. Переносим только аварийный вход,
# права, доставку, валидацию состояния, чтение выпуска /news и тесты.
ARG BASE=ucho-base:ae89d93ab4335a9084511da14146b69d217af233
FROM ${BASE}
ARG SAFE_TREE
ENV UCHO_VERSION=reserve-${SAFE_TREE}
LABEL org.ucho.recovery="3" \
      org.ucho.reserve="ae89d93ab4335a9084511da14146b69d217af233" \
      org.ucho.overlay="${SAFE_TREE}"
COPY bot/main.py bot/llm_schema.py bot/lisa_text.py bot/llm.py bot/ratelimit.py bot/
# /news и /send используют тот же выбор режима, что и остальные ответы.
# В старой основе нет generation(), а история разделена по режимам.
COPY bot/lisa_mode.py bot/apple_telegram.py bot/formatting.py bot/
COPY bot/groups/voice.py bot/groups/delivery.py bot/groups/channels.py bot/groups/runtime.py bot/groups/store.py bot/groups/
COPY bot/owner/maintenance.py bot/owner/waiting.py bot/owner/
COPY bot/services/private_reply.py bot/services/returns.py bot/services/dialogue_memory.py bot/services/waiting_messages.py bot/services/
COPY bot/owner/dashboard.py bot/owner/service.py bot/owner/flow.py bot/owner/router.py bot/owner/compose.py bot/owner/war.py bot/owner/news_pages.py bot/owner/
# Обработчик /news в /send использует общее меню и формат черновика публикации.
COPY bot/owner/selection.py bot/owner/selection_jobs.py bot/owner/publications.py bot/owner/preferences.py bot/owner/review.py bot/owner/delivery.py bot/owner/
COPY bot/owner/message_links.py bot/owner/modes.py bot/owner/
COPY bot/groups/channel_history.py bot/groups/
COPY bot/owner/admin.py bot/owner/channel_panel.py bot/owner/
COPY bot/repositories/request_state.py bot/repositories/
COPY bot/services/private_delivery.py bot/services/news_format.py bot/services/war_voice.py bot/services/
COPY bot/services/news_day.py bot/services/war_news.py bot/services/
COPY prompts/apples/war.md prompts/apples/war-examples.md prompts/apples/war-choice.md prompts/apples/war-variant.md prompts/apples/
COPY deploy/check_rollback.py deploy/check_storage.py deploy/
COPY tests/test_rollback_guard.py tests/test_reserve.py tests/
COPY tests/test_lisa_mode.py tests/test_maintenance_modes.py tests/test_waiting.py tests/
COPY tests/test_send_formatting.py tests/
COPY tests/test_news_day.py tests/test_news_views.py tests/test_news_buttons.py tests/test_war.py tests/test_mvp_telegram.py tests/
COPY tests/smoke/test_war_news.py tests/smoke/
CMD ["python", "-m", "bot.main", "--reserve"]
