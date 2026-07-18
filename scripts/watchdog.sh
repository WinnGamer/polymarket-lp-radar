#!/usr/bin/env bash
# External liveness watchdog for the production Docker service.
#
# Docker's restart policy handles process exits, while its healthcheck only
# labels a hung container as unhealthy. This script closes that gap: cron runs
# it outside the container, it restarts missing/stopped/unhealthy services, and
# it sends transition notifications through Telegram. Repeated restart attempts
# are throttled to avoid a tight restart loop.
set -uo pipefail

PROJECT_DIR="${PROJECT_DIR:-/opt/lp-radar-paid}"
COMPOSE_FILE="${COMPOSE_FILE:-${PROJECT_DIR}/docker-compose.paid.yml}"
SERVICE="${SERVICE:-lp-radar-paid}"
ENV_FILE="${ENV_FILE:-/etc/lp-radar-paid/bot.env}"
STATE_DIR="${STATE_DIR:-/var/lib/lp-radar-watchdog}"
STATE_FILE="${STATE_FILE:-${STATE_DIR}/state}"
RESTART_FILE="${RESTART_FILE:-${STATE_DIR}/last_restart}"
RESTART_RETRY_SEC="${RESTART_RETRY_SEC:-600}"
WATCHDOG_DRY_RUN="${WATCHDOG_DRY_RUN:-0}"

mkdir -p "$STATE_DIR" || exit 1
chmod 700 "$STATE_DIR" 2>/dev/null || true

log() {
    printf '%s watchdog: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

env_value() {
    local key="$1" value
    value="$(grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
    value="${value%\"}"
    value="${value#\"}"
    value="${value%\'}"
    value="${value#\'}"
    printf '%s' "$value"
}

TOKEN="$(env_value TELEGRAM_BOT_TOKEN)"
ADMIN="$(env_value ADMIN_CHAT_ID)"

notify() {
    [ -n "$TOKEN" ] && [ -n "$ADMIN" ] || return 0
    curl -fsS --max-time 15 \
        "https://api.telegram.org/bot${TOKEN}/sendMessage" \
        -d chat_id="$ADMIN" -d parse_mode=HTML -d text="$1" >/dev/null || true
}

compose() {
    docker compose --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" "$@"
}

container_id="$(compose ps --all -q "$SERVICE" 2>/dev/null | head -n 1 || true)"
running="false"
health="missing"

if [ -n "$container_id" ]; then
    running="$(docker inspect --format='{{.State.Running}}' "$container_id" 2>/dev/null || echo false)"
    health="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null || echo unknown)"
fi

previous="$(cat "$STATE_FILE" 2>/dev/null || echo up)"

if [ "$running" = "true" ] && { [ "$health" = "healthy" ] || [ "$health" = "none" ]; }; then
    if [ "$previous" = "down" ]; then
        notify "<b>LP Radar recovered</b> — container is ${health}."
        log "recovered (container=${container_id}, health=${health})"
    fi
    printf 'up\n' > "$STATE_FILE"
    exit 0
fi

# A newly-created container may remain in Docker's normal `starting` state
# during start_period. Do not fight the deploy workflow by restarting it.
if [ "$running" = "true" ] && [ "$health" = "starting" ]; then
    log "container is starting; waiting for Docker healthcheck"
    exit 0
fi

printf 'down\n' > "$STATE_FILE"
if [ "$previous" != "down" ]; then
    notify "<b>LP Radar DOWN</b> — running=${running}, health=${health}. Automatic recovery will be attempted."
    log "down detected (container=${container_id:-none}, running=${running}, health=${health})"
fi

now="$(date +%s)"
last_restart="$(cat "$RESTART_FILE" 2>/dev/null || echo 0)"
case "$last_restart" in
    ''|*[!0-9]*) last_restart=0 ;;
esac
if [ $((now - last_restart)) -lt "$RESTART_RETRY_SEC" ]; then
    log "restart throttled; last attempt was $((now - last_restart))s ago"
    exit 0
fi
printf '%s\n' "$now" > "$RESTART_FILE"

if [ "$WATCHDOG_DRY_RUN" = "1" ]; then
    log "dry-run: would recover service ${SERVICE}"
    exit 0
fi

if [ "$running" = "true" ]; then
    log "restarting unhealthy service ${SERVICE}"
    action="restart"
    compose restart "$SERVICE"
    result=$?
else
    log "starting missing/stopped service ${SERVICE}"
    action="start"
    compose up -d "$SERVICE"
    result=$?
fi

if [ "$result" -eq 0 ]; then
    notify "<b>LP Radar recovery requested</b> — ${action} command succeeded; waiting for healthy state."
    exit 0
fi

notify "<b>LP Radar recovery FAILED</b> — ${action} command exited ${result}. Manual intervention required."
log "recovery command failed (action=${action}, exit=${result})"
exit "$result"
