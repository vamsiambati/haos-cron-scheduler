#!/usr/bin/env bash
set -euo pipefail

OPTIONS_FILE="/data/options.json"
DATA_DIR="${SCHEDULER_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR"

read_option() {
    local key="$1"
    local default_val="$2"
    if [ -f "$OPTIONS_FILE" ]; then
        local val
        val=$(jq -r --arg k "$key" '.[$k] // empty' "$OPTIONS_FILE" 2>/dev/null || true)
        if [ -n "$val" ] && [ "$val" != "null" ]; then
            printf '%s' "$val"
            return 0
        fi
    fi
    printf '%s' "$default_val"
}

export TZ="$(read_option "timezone" "${TZ:-UTC}")"
export SCHEDULER_TIMEZONE="$TZ"
export SCHEDULER_LOG_LEVEL="$(read_option "log_level" "info")"
export SCHEDULER_DEFAULT_NOTIFY="$(read_option "default_ha_notify_service" "notify.notify")"
export SCHEDULER_PUBLISH_HA_ENTITIES="$(read_option "publish_ha_entities" "true")"
export SCHEDULER_FIRE_HA_EVENTS="$(read_option "fire_ha_events" "true")"
export SCHEDULER_REQUEST_TIMEOUT="$(read_option "request_timeout_seconds" "25")"
export SCHEDULER_COMMAND_TIMEOUT="$(read_option "command_timeout_seconds" "60")"
export SCHEDULER_DB_PATH="$DATA_DIR/scheduler.db"

if [ -f "/usr/share/zoneinfo/$TZ" ]; then
    ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime || true
    echo "$TZ" > /etc/timezone || true
fi

echo "[scheduler] Starting Cron Scheduler & Notifier (TZ=$TZ, log_level=$SCHEDULER_LOG_LEVEL)"

exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8099 \
    --loop asyncio \
    --proxy-headers \
    --forwarded-allow-ips="*" \
    --log-level "$SCHEDULER_LOG_LEVEL"
