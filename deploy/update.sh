#!/usr/bin/env bash
set -Eeuo pipefail

BASE_DIR="${BASE_DIR:-/srv/ucho}"
APP_DIR="${APP_DIR:-$BASE_DIR/app}"
SKIP_TESTS="${SKIP_TESTS:-0}"
PYTHON_BASE_IMAGE="${PYTHON_BASE_IMAGE:-mirror.gcr.io/library/python:3.12-slim}"
export PYTHON_BASE_IMAGE
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib.sh"

[ -d "$APP_DIR/.git" ] || die "Bot repo not found at $APP_DIR"
[ -f "$APP_DIR/docker-compose.yml" ] || die "docker-compose.yml not found at $APP_DIR"
[ -f "$APP_DIR/.env" ] || die ".env not found at $APP_DIR"

log "Pulling bot code"
before_head="$(git -C "$APP_DIR" rev-parse HEAD)"
git -C "$APP_DIR" pull --ff-only
after_head="$(git -C "$APP_DIR" rev-parse HEAD)"
if [ "${UCHO_UPDATE_REEXECED:-0}" != "1" ] && [ "$before_head" != "$after_head" ]; then
  log "Bot code changed; restarting update script from the new checkout"
  export BASE_DIR APP_DIR SKIP_TESTS PYTHON_BASE_IMAGE
  export UCHO_UPDATE_REEXECED=1
  exec bash "$APP_DIR/deploy/update.sh" "$@"
fi

preflight_env

release_bot
log "Update done"
