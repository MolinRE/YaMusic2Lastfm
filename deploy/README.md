# Деплой на сервер (Docker, стиль /root/apps)

Демон живёт в `/root/apps/ya-music-2-lastfm` и запускается как Docker-контейнер
`ynison-scrobbler` с `--restart unless-stopped`.

## 1. Код на сервере

```bash
git clone https://github.com/MolinRE/YaMusic2Lastfm /root/apps/ya-music-2-lastfm
# обновление:
cd /root/apps/ya-music-2-lastfm && git pull
```

## 2. Секреты (заполняет владелец, не коммитятся)

```bash
cd /root/apps/ya-music-2-lastfm
./deploy/set-secrets.sh   # ввод без эха: LASTFM_API_KEY, LASTFM_API_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
```

Скрипт пишет значения в `.env` (права 600), не печатая их и не оставляя в истории shell.

В `.env` на сервере пути должны указывать в том:

```env
YANDEX_SESSION_FILE=/data/yandex_session.json
DB_PATH=/data/state.db
```

## 3. Сессия Яндекса (один раз)

- либо перенести готовый `data/yandex_session.json` (права 600) в `/root/apps/ya-music-2-lastfm/data/`;
- либо перевыпустить на сервере:

```bash
docker run --rm -it --env-file .env -v "$PWD/data:/data" \
  -e YANDEX_SESSION_FILE=/data/yandex_session.json \
  ynison-scrobbler:latest auth-yandex
```

## 4. Авторизация Last.fm (один раз, интерактивно)

Нужен доступ к `www.last.fm` в браузере (при блокировке — VPN).

```bash
docker run --rm -it --env-file .env -v "$PWD/data:/data" \
  -e YANDEX_SESSION_FILE=/data/yandex_session.json \
  ynison-scrobbler:latest auth-lastfm
```

Команда печатает ссылку, ждёт нажатия Enter и кладёт `session_key` в
`data/yandex_session.json` (права 600).

## 5. Сборка и запуск

```bash
chmod +x deploy/run.sh
./deploy/run.sh
```

Скрипт собирает образ из текущих исходников, останавливает старый контейнер и
поднимает новый с `--env-file .env` и томом `data → /data`.

## 6. Проверка

```bash
docker logs -f --tail 100 ynison-scrobbler
```

В логах: `Now Playing: ...`, `Scrobble: ...`, `История: стартовый снапшот ...`.
Секретов в логах нет.

## Полезные команды

```bash
# диагностика из контейнера (не меняет состояние)
docker exec ynison-scrobbler ynison-scrobbler probe-history
docker exec ynison-scrobbler ynison-scrobbler probe
docker exec ynison-scrobbler ynison-scrobbler status

# перезапуск после правки .env
./deploy/run.sh
```
