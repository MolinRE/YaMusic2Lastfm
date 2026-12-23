#!/bin/sh
# Интерактивная запись секретов в .env (ввод не эхоится и не попадает в историю).
# Запускается владельцем в своём терминале:
#   на сервере:      cd /root/apps/ya-music-2-lastfm && ./set-secrets.sh
#   в репозитории:   ./deploy/set-secrets.sh
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -n "$APP_DIR" ]; then
    cd "$APP_DIR"
elif [ -f "$SCRIPT_DIR/.env.example" ]; then
    cd "$SCRIPT_DIR"                 # лежит прямо в папке приложения (сервер)
elif [ -f "$SCRIPT_DIR/../.env.example" ]; then
    cd "$SCRIPT_DIR/.."              # лежит в deploy/ внутри репозитория
else
    cd "${APP_DIR:-/root/apps/ya-music-2-lastfm}"
fi

ENV_FILE=.env

if [ ! -f "$ENV_FILE" ]; then
    cp .env.example "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

read_secret() {
    name="$1"
    printf "%s" "$name: "
    stty -echo
    IFS= read -r value || true
    stty echo
    printf "\n"
    if [ -z "$value" ]; then
        echo "  пропущено (оставлено как есть)"
        return 0
    fi
    grep -v "^${name}=" "$ENV_FILE" > "$ENV_FILE.tmp" || true
    printf "%s=%s\n" "$name" "$value" >> "$ENV_FILE.tmp"
    cat "$ENV_FILE.tmp" > "$ENV_FILE"
    rm -f "$ENV_FILE.tmp"
    chmod 600 "$ENV_FILE"
    echo "  сохранено"
}

echo "Ввод секретов (пустой Enter — оставить текущее значение):"
read_secret LASTFM_API_KEY
read_secret LASTFM_API_SECRET
read_secret TELEGRAM_BOT_TOKEN
read_secret TELEGRAM_CHAT_ID
echo "Готово: $ENV_FILE (права 600)."
