#!/bin/sh
# Интерактивная авторизация Last.fm (один раз). Запускается владельцем в терминале:
#   ./deploy/auth-lastfm.sh
# Печатает ссылку, после подтверждения в браузере ждёт Enter и сохраняет session_key
# в data/yandex_session.json (права 600).
set -e

APP_DIR="${APP_DIR:-/root/apps/ya-music-2-lastfm}"
cd "$APP_DIR"
mkdir -p data && chmod 700 data

docker run --rm -it \
    --env-file .env \
    -e YANDEX_SESSION_FILE=/data/yandex_session.json \
    -v "$APP_DIR/data:/data" \
    ynison-scrobbler:latest auth-lastfm
