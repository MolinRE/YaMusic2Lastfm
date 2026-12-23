# Деплой: CI/CD через GitHub Actions → GHCR → VPS

Целевая схема: **каждый push в `main` автоматически выкатывается на сервер**.
Сборка идёт в GitHub Actions, на VPS ничего не собирается — только `docker pull`
и перезапуск контейнера.

```
push в main
  └─ GitHub Actions (.github/workflows/ci-cd.yml)
       1) test   — ruff + pytest
       2) build  — docker build → push в GHCR
                   ghcr.io/molinre/yamusic2lastfm:sha-<short> + :latest
       3) deploy — SSH на VPS: docker pull → stop/rm → docker run
                   (при падении — откат на предыдущий образ)
```

Образы: `ghcr.io/molinre/yamusic2lastfm`. Деплоится неизменяемый тег
`sha-<7 символов коммита>`, `latest` обновляется для удобства.

## Один раз: секреты GitHub

Settings → Secrets and variables → Actions → New repository secret:

| Секрет | Значение |
|---|---|
| `VPS_HOST` | `144.31.180.71` |
| `VPS_SSH_KEY` | приватная часть deploy-ключа `~/.ssh/gha_yamusic2lastfm` на рабочей машине (публичная уже в `/root/.ssh/authorized_keys` на VPS) |
| `VPS_USER` | *(опционально)* пользователь SSH, по умолчанию `root` |
| `VPS_APP_DIR` | *(опционально)* каталог на VPS, по умолчанию `/root/apps/ya-music-2-lastfm` |

Docker-токены в секреты класть не нужно: GHCR логинится `GITHUB_TOKEN`'ом из
workflow (и на push образа, и на pull с сервера).

## Как устроен сервер (VPS)

На VPS репозитория нет — только каталог состояния `/root/apps/ya-music-2-lastfm`:

```
/root/apps/ya-music-2-lastfm/
├── .env              # секреты (600): ключи Last.fm, Telegram, пути
├── data/             # постоянное состояние (600): yandex_session.json, state.ledger.json
├── .env.example
├── set-secrets.sh    # интерактивная запись секретов в .env
└── auth-lastfm.sh    # интерактивная переавторизация Last.fm
```

Контейнер: `ynison-scrobbler`, `--restart unless-stopped`,
`--env-file .env`, том `data → /data`. Секреты и сессия в образ не попадают.

## Один раз на сервере: первичная настройка

Если каталог ещё не настроен — положи туда `.env.example` и скрипты:

```bash
mkdir -p /root/apps/ya-music-2-lastfm/data && chmod 700 /root/apps/ya-music-2-lastfm/data
cd /root/apps/ya-music-2-lastfm
# .env.example, set-secrets.sh, auth-lastfm.sh — из репозитория (deploy/)
```

В `.env` на сервере пути:

```env
YANDEX_SESSION_FILE=/data/yandex_session.json
DB_PATH=/data/state.db
```

Секреты (ввод без эха, значения не попадают в историю shell):

```bash
./set-secrets.sh   # LASTFM_API_KEY, LASTFM_API_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
```

Сессия Яндекса — командой `/reauth` в Telegram-боте (Device Flow) или
`ynison-scrobbler auth-yandex` в контейнере. Авторизация Last.fm — один раз:

```bash
./auth-lastfm.sh
```

## Обновление (штатно)

Ничего делать не нужно: `git push` в `main` → Actions собирает, публикует в GHCR
и перезапускает контейнер на VPS. Прогресс — вкладка **Actions** в GitHub.

Ручные вспомогательные команды:

```bash
# логи и статус контейнера
docker logs -f --tail 100 ynison-scrobbler
docker ps --filter name=ynison-scrobbler

# диагностика внутри контейнера (не меняет состояние)
docker exec ynison-scrobbler ynison-scrobbler probe-history
docker exec ynison-scrobbler ynison-scrobbler probe
docker exec ynison-scrobbler ynison-scrobbler status

# перезапустить вручную после правки .env (образ из GHCR)
docker login ghcr.io -u MolinRE   # токен с правом read:packages, затем docker pull ...
docker pull ghcr.io/molinre/yamusic2lastfm:latest
```

## Откат

```bash
docker pull ghcr.io/molinre/yamusic2lastfm:sha-<предыдущий_коммит>
docker stop ynison-scrobbler && docker rm ynison-scrobbler
docker run -d --name ynison-scrobbler --restart unless-stopped \
  --env-file /root/apps/ya-music-2-lastfm/.env \
  -e YANDEX_SESSION_FILE=/data/yandex_session.json -e DB_PATH=/data/state.db \
  -v /root/apps/ya-music-2-lastfm/data:/data \
  ghcr.io/molinre/yamusic2lastfm:sha-<предыдущий_коммит> run
```

Или в GitHub: Actions → нужный прошлый run деплоя → *Re-run all jobs*.

При падении контейнера после деплоя workflow сам откатывает предыдущий образ.

## Проверка

В логах контейнера: `Now Playing: ...`, `Scrobble: ...`,
`История: стартовый снапшот ...`. Секретов в логах нет.
