#!/usr/bin/env bash
# LP Radar watchdog — runs ON THE DROPLET from cron, OUTSIDE the bot container,
# so it can alert the admin even when the bot process itself is down/hung (the
# case the in-app startup ping can't cover).
#
# It watches the freshness of the heartbeat file the bot rewrites every
# HEARTBEAT_INTERVAL_SEC (default 60s). If it goes stale past STALE_SEC the bot
# is hung or dead → send a Telegram alert to the admin, using the bot token from
# the compose .env (the Telegram API is independent of the bot process, so this
# works even when the container is down). Alerts only on state TRANSITIONS
# (down↔up), so it won't spam every run.
#
# Install (on the droplet, once):
#   chmod +x /opt/lp-radar/scripts/watchdog.sh
#   ( crontab -l 2>/dev/null; echo '*/2 * * * * /opt/lp-radar/scripts/watchdog.sh' ) | crontab -
# Test it: stop the bot (docker compose stop) and wait ~5 min → expect a 🔴 ping.
set -uo pipefail

# --- config (override via env in the crontab line if paths differ) ---
ENV_FILE="${ENV_FILE:-/opt/lp-radar/.env}"
HEARTBEAT="${HEARTBEAT:-/var/lib/docker/volumes/lpradar-data/_data/heartbeat}"
STALE_SEC="${STALE_SEC:-300}"                 # 5 min stale = down
STATE="${STATE:-/tmp/lpradar-watchdog.state}"

# --- pull token + admin id from the compose .env ---
TOKEN="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '\042\047')"
ADMIN="$(grep -E '^ADMIN_CHAT_ID=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '\042\047')"
[ -z "$TOKEN" ] || [ -z "$ADMIN" ] && { echo "watchdog: missing TOKEN/ADMIN in $ENV_FILE" >&2; exit 0; }

notify() {  # $1 = message
    curl -s --max-time 15 "https://api.telegram.org/bot${TOKEN}/sendMessage" \
        -d chat_id="${ADMIN}" -d parse_mode=HTML -d text="$1" >/dev/null || true
}

now=$(date +%s)
if [ -f "$HEARTBEAT" ]; then
    age=$(( now - $(stat -c %Y "$HEARTBEAT") ))
else
    age=999999
fi
prev="$(cat "$STATE" 2>/dev/null || echo up)"

if [ "$age" -gt "$STALE_SEC" ]; then
    if [ "$prev" != "down" ]; then
        notify "🔴 <b>LP Radar DOWN</b> — heartbeat stale ${age}s (>${STALE_SEC}s). Check: <code>docker ps</code> / <code>docker compose logs --tail=50</code>."
        echo down > "$STATE"
    fi
else
    if [ "$prev" = "down" ]; then
        notify "🟢 <b>LP Radar recovered</b> — heartbeat fresh again (${age}s)."
    fi
    echo up > "$STATE"
fi
