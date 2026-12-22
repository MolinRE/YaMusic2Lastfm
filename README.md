# YaMusic2Lastfm

Демон, который скробблит прослушивания **Яндекс.Музыки** (в том числе с **Яндекс Станции**
и других устройств) в **Last.fm**.

Работает без браузера и телефона: подписывается на внутренний протокол синхронизации
плеера Яндекса **Ynison** и в реальном времени видит, что играет на любом устройстве
аккаунта.

> Почему не плагин для Chrome и не выгрузка истории — см. [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Возможности

- 🎧 Скробблинг с любого устройства аккаунта, включая умную колонку (**Яндекс Станция**).
- ⏱ Корректные `timestamp` по правилам Last.fm (≥50% трека или 4 минуты, минимум 30 сек).
- 🛰 «Now Playing» в Last.fm в реальном времени.
- 🛡 Устойчивость 24/7: автопереподключение, ретраи.
- 📲 **Telegram-бот**: уведомления о поломках и перевыпуск сессии Яндекса по команде.

### Два источника прослушиваний

1. **Ynison** (WebSocket, реальное состояние плеера) — основной путь для телефона/веба/десктопа.
2. **History fallback** (`/users/{uid}/contexts`) — опрос истории прослушиваний.
   Нужен для умных колонок (Станция/Алиса): они **не участвуют в Ynison-сессии**,
   но их прослушивания попадают в историю с `client: "alice"`. Запись в истории
   появляется по окончании трека (`timestamp` = момент окончания), поэтому старт
   трека оценивается по времени предыдущей записи в том же контексте.

Оба пути сходятся в один скробблер; дубли отсекаются реестром (по `track_id` и окну времени).

## Установка

```bash
git clone https://github.com/MolinRE/YaMusic2Lastfm
cd YaMusic2Lastfm
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
cp .env.example .env   # заполнить ключи
```

## Настройка (один раз)

1. **Last.fm API**: создай аккаунт на https://www.last.fm/api/account/create,
   пропиши `LASTFM_API_KEY` и `LASTFM_API_SECRET` в `.env`.
2. **Авторизация Last.fm**:
   ```bash
   ynison-scrobbler auth-lastfm
   ```
3. **Авторизация Яндекса** (Device Flow):
   ```bash
   ynison-scrobbler auth-yandex
   ```
4. **Telegram-бот**: создай бота у `@BotFather`, положи токен в `TELEGRAM_BOT_TOKEN`,
   свой id — в `TELEGRAM_CHAT_ID` (узнать у `@userinfobot`).
5. **Проверка**: включи музыку на колонке и выполни
   ```bash
   ynison-scrobbler probe
   ```

## Запуск

```bash
ynison-scrobbler run
```

Долгоживущий процесс: Docker или systemd (см. `deploy/`).

## Команды Telegram-бота

| Команда | Действие |
|---|---|
| `/status` | Что сейчас отслеживается / статус скробблинга |
| `/reauth` | Перевыпустить сессию Яндекса (Device Flow прямо в чате) |
| `/pause` | Приостановить скробблинг |
| `/resume` | Возобновить скробблинг |

## CLI

```
ynison-scrobbler auth-yandex     # Device Flow Яндекса
ynison-scrobbler auth-lastfm     # desktop-auth Last.fm
ynison-scrobbler probe           # что играет сейчас (проверка Ynison)
ynison-scrobbler probe-history   # последние прослушивания из истории (fallback)
ynison-scrobbler run             # демон
ynison-scrobbler status          # краткий статус по локальным данным
```

### Диагностика Ynison (`probe`)

`probe` показывает активное устройство, список всех устройств (в т.ч. `SMART_SPEAKER`),
текущий трек с исполнителем (резолвится через REST API) и позицию воспроизведения:

```bash
ynison-scrobbler probe              # один снимок состояния
ynison-scrobbler probe --listen 60  # слушать поток 60 секунд (видно смены треков/пауз)
ynison-scrobbler probe --raw        # сырой JSON состояния
ynison-scrobbler probe --no-meta    # без REST-резолва исполнителя
```

`probe` использует собственный `device_id`, поэтому не вытесняет работающий демон.

> На сервере без доступа к Last.fm/Telegram (или локально) `probe` всё равно работает —
> он ходит только в Яндекс.

## Полезное на будущее

Демон развёрнут на сервере как Docker-контейнер `ynison-scrobbler`
(подробности — [`deploy/README.md`](deploy/README.md)).

- **Обновить код на сервере** (пересоберёт образ и перезапустит контейнер):
  ```bash
  cd /root/apps/ya-music-2-lastfm && git pull && ./deploy/run.sh
  ```
- **Логи**:
  ```bash
  docker logs -f ynison-scrobbler
  ```
- **Диагностика внутри контейнера** (не меняет состояние):
  ```bash
  docker exec ynison-scrobbler ynison-scrobbler probe-history  # последние прослушивания
  docker exec ynison-scrobbler ynison-scrobbler probe           # что играет сейчас (Ynison)
  docker exec ynison-scrobbler ynison-scrobbler status          # наличие сессий/ключей
  ```
- **Секреты** живут только на сервере: `.env` и `data/yandex_session.json` (права 600; в git/образ не попадают).
  - Записать/обновить ключи Last.fm и Telegram без эха и истории shell:
    ```bash
    ./deploy/set-secrets.sh
    ```
  - Перед первым запуском бота напиши ему `/start` в Telegram, иначе `TELEGRAM_CHAT_ID` даст `chat not found`.
  - Перевыпустить сессию Яндекса: команда `/reauth` в Telegram-боте (Device Flow в чате) или
    `ynison-scrobbler auth-yandex` в контейнере.
  - Переавторизовать Last.fm (если протух `session_key`): `./deploy/auth-lastfm.sh` (интерактивно, на сервере).
- **Чтение статистики Last.fm через API** (`user.getInfo`, `user.getRecentTracks`) теперь требует
  активной подписки Last.fm Pro (`error 33`); запись (`track.scrobble`, `track.updateNowPlaying`)
  работает без Pro и проверяется по логам контейнера.

## Разработка

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
```

## Лицензия

MIT
