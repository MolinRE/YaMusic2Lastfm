#!/bin/sh
# Запуск/обновление контейнера ynison-scrobbler на сервере.
# Секреты берутся из .env рядом со скриптом (--env-file), в образ не попадают.
set -e

APP_DIR="${APP_DIR:-/root/apps/ya-music-2-lastfm}"
IMAGE="${IMAGE:-ynison-scrobbler:latest}"
NAME="${NAME:-ynison-scrobbler}"

cd "$APP_DIR"

if [ ! -f .env ]; then
    echo "Нет $APP_DIR/.env — заполни его (см. .env.example) и повтори." >&2
    exit 1
fi
chmod 600 .env
mkdir -p data
chmod 700 data

docker build -f deploy/Dockerfile -t "$IMAGE" . 

docker stop "$NAME" >/dev/null 2>&1 || true
docker rm "$NAME" >/dev/null 2>&1 || true

docker run -d \
    --name "$NAME" \
    --restart unless-stopped \
    --env-file .env \
    -e YANDEX_SESSION_FILE=/data/yandex_session.json \
    -e DB_PATH=/data/state.db \
    -v "$APP_DIR/data:/data" \
    "$IMAGE" run
