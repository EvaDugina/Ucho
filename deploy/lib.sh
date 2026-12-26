#!/usr/bin/env bash

BRANCH="${BRANCH:-master}"

log() {
  printf '\n==> %s\n' "$*"
}

sync_release_branch() {
  local target="refs/remotes/origin/$BRANCH"
  # Явный refspec работает и для старой копии, отслеживавшей только main.
  git -C "$APP_DIR" fetch origin "refs/heads/$BRANCH:$target"
  # Старый update.sh при первом обновлении мог уже передвинуть HEAD и вызвать
  # новый скрипт. При следующих выпусках метка переживёт и exec, и сбой сборки.
  if ! git -C "$APP_DIR" rev-parse --verify -q refs/ucho/live >/dev/null; then
    local before=HEAD
    if [[ ${UCHO_UPDATE_REEXECED:-0} == 1 ]]; then before='HEAD@{1}'; fi
    if [[ $(git -C "$APP_DIR" rev-parse --verify "$before") != $(git -C "$APP_DIR" rev-parse --verify "$target") ]]; then
      git -C "$APP_DIR" update-ref --no-deref refs/ucho/live "$before" ||
        log "Не удалось запомнить исходную версию для обзора"
    fi
  fi
  if git -C "$APP_DIR" show-ref --verify --quiet "refs/heads/$BRANCH"; then
    git -C "$APP_DIR" merge-base --is-ancestor "refs/heads/$BRANCH" "$target" ||
      die "Local $BRANCH has commits outside origin/$BRANCH"
    git -C "$APP_DIR" switch "$BRANCH"
    git -C "$APP_DIR" merge --ff-only "$target"
  else
    git -C "$APP_DIR" switch -c "$BRANCH" "$target"
  fi
}

notify_owner() {
  local target since range
  target=$(git rev-parse --verify HEAD) || return 1
  if since=$(git rev-parse --verify -q refs/ucho/live); then
    range=("$since..$target")
  else
    # На новой установке достаточно описания последнего изменения.
    range=(-1 "$target")
  fi
  git update-ref --no-deref refs/ucho/live "$target" ||
    log "Не удалось запомнить версию для следующего обзора"
  git log --no-merges --no-show-signature --no-notes --no-color --encoding=UTF-8 \
    --format='%s%x00%(trailers:key=Patch-note,valueonly,unfold,separator=%x00)' "${range[@]}" |
    compose_cmd exec -T bot python -m deploy.patch_notes "$target"
}

release_bot() {
  cd "$APP_DIR"
  UCHO_VERSION=$(git describe --tags --always HEAD 2>/dev/null || git rev-parse --verify HEAD) || UCHO_VERSION=
  export UCHO_VERSION
  compose_cmd build bot
  if [ "$SKIP_TESTS" != "1" ]; then
    compose_cmd run --rm --no-deps -e VAULT_PATH=/tmp/ucho-test bot pytest tests/smoke
  fi
  compose_cmd stop bot
  compose_cmd run --rm --no-deps bot python -m deploy.remove_legacy_library
  compose_cmd up -d --no-build bot
  compose_cmd exec -T bot sh -ec 'test ! -e /vault/books && test ! -L /vault/books'
  compose_cmd exec -T bot python -m deploy.verify_menu
  compose_cmd ps bot
  compose_cmd logs --tail=80 bot
  notify_owner || log "Бот обновлён. Telegram не подтвердил доставку обзора владельцу"
}

die() {
  printf '\nERROR: %s\n' "$*" >&2
  exit 1
}

env_file() {
  printf '%s/.env' "$APP_DIR"
}

env_value() {
  local key="$1"
  local file
  file="$(env_file)"
  [ -f "$file" ] || return 0
  grep -E "^${key}=" "$file" | tail -n 1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

require_env_value() {
  local key="$1"
  local value
  value="$(env_value "$key" || true)"
  if [ -z "$value" ]; then
    die "Fill $key in $(env_file) and run this script again"
  fi
}

require_llm_key() {
  local openrouter_key
  local aitunnel_key
  openrouter_key="$(env_value "OPENROUTER_API_KEY" || true)"
  aitunnel_key="$(env_value "AITUNNEL_API_KEY" || true)"
  if [ -z "$openrouter_key" ] && [ -z "$aitunnel_key" ]; then
    die "Fill OPENROUTER_API_KEY (preferred) or AITUNNEL_API_KEY in $(env_file) and run this script again"
  fi
}

preflight_env() {
  local missing=()
  local key
  local value
  for key in TELEGRAM_BOT_TOKEN OWNER_TELEGRAM_ID VAULT_HOST_PATH; do
    value="$(env_value "$key" || true)"
    if [ -z "$value" ]; then
      missing+=("$key")
    fi
  done

  local openrouter_key
  local aitunnel_key
  openrouter_key="$(env_value "OPENROUTER_API_KEY" || true)"
  aitunnel_key="$(env_value "AITUNNEL_API_KEY" || true)"
  if [ -z "$openrouter_key" ] && [ -z "$aitunnel_key" ]; then
    missing+=("OPENROUTER_API_KEY or AITUNNEL_API_KEY")
  fi

  if [ "${#missing[@]}" -gt 0 ]; then
    local joined=""
    for key in "${missing[@]}"; do
      if [ -n "$joined" ]; then
        joined="$joined, "
      fi
      joined="$joined$key"
    done
    die "Fill required variables in $(env_file): $joined"
  fi

}

compose_cmd() {
  local files=(-f docker-compose.yml)
  if proxy_uses_loopback; then
    [ -f "$APP_DIR/docker-compose.proxy.yml" ] || die "docker-compose.proxy.yml not found at $APP_DIR"
    files+=(-f docker-compose.proxy.yml)
  fi

  docker compose "${files[@]}" "$@"
}

proxy_uses_loopback() {
  local key
  local value
  for key in TELEGRAM_PROXY_URL HTTP_PROXY HTTPS_PROXY ALL_PROXY; do
    value="$(env_value "$key" || true)"
    case "$value" in
      *://127.* | *://localhost:* | *://[::1]:*)
        return 0
        ;;
    esac
  done
  if [ "${USE_HOST_NETWORK_PROXY:-0}" = "1" ]; then
    return 0
  fi
  return 1
}
