#!/bin/sh
# Интерактивная авторизация Last.fm (один раз). Запускается владельцем в терминале на сервере:
#   ./auth-lastfm.sh
# Печатает ссылку, после подтверждения в браузере ждёт Enter и сохраняет session_key
# в data/yandex_session.json (права 600).
set -e

APP_DIR="${APP_DIR:-/root/apps/ya-music-2-lastfm}"
CONTAINER_NAME="${CONTAINER_NAME:-ynison-scrobbler}"
DEFAULT_IMAGE="ghcr.io/molinre/yamusic2lastfm:latest"

cd "$APP_DIR"
mkdir -p data && chmod 700 data

# Берём образ уже работающего контейнера (он гарантированно есть локально),
# иначе — образ из GHCR (нужен предварительный docker login ghcr.io).
IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || true)"
[ -n "$IMAGE" ] || IMAGE="$DEFAULT_IMAGE"

docker run --rm -it \
    --env-file .env \
    -e YANDEX_SESSION_FILE=/data/yandex_session.json \
    -v "$APP_DIR/data:/data" \
    "$IMAGE" auth-lastfm
