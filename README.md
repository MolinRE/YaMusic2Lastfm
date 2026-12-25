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

### Экономия лимитов Яндекса

`api.music.yandex.net` периодически отвечает `HTTP 429` (`Concurrency limit exceeded` /
`too-many-requests`). Чтобы не упираться в лимиты:

- запросы к REST API Яндекса (история, резолв треков, настройки аккаунта) идут
  через общий троттл — не более одного одновременного запроса;
- при `429` на запросе истории делаются быстрые повторы (через 1 с и 2.5 с) — кратковременный
  всплеск лимита не приводит ни к пропуску опроса, ни к уведомлению;
- базовый интервал опроса истории — `HISTORY_POLL_INTERVAL_SEC` (по умолчанию 45 с);
  при `429`/ошибках он растёт: `45 → 90 → 180 → 300` до
  `HISTORY_BACKOFF_MAX_SEC` (по умолчанию 300 с), с учётом заголовка `Retry-After`;
  после успешного опроса возвращается к базовому;
- на паузе (`/pause`) история не опрашивается;
- длительности треков из истории резолвятся только для самых свежих событий
  каждого контекста (не более 5 запросов за опрос), остальное догружается позже.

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

Долгоживущий процесс: Docker-контейнер; прод деплоится автоматически через
GitHub Actions (см. [`deploy/README.md`](deploy/README.md)).

## Команды Telegram-бота

| Команда | Действие |
|---|---|
| `/status` | Что сейчас отслеживается / статус скробблинга |
| `/reauth` | Перевыпустить сессию Яндекса (Device Flow прямо в чате) |
| `/pause` | Приостановить скробблинг |
| `/resume` | Возобновить скробблинг |
| `/fix` | Добавить правку метаданных (диалогом или одной строкой) |
| `/fixes` | Прислать словарь правок файлом `corrections.json` |
| `/unfix` | Список правил с id или удалить правило: `/unfix 3` |
| `/cancel` | Отменить начатый диалог `/fix` |

### Правки метаданных (словарь исправлений)

Яндекс.Музыка иногда отдаёт «грязные» названия/исполнителей. Словарь правок
подменяет название, исполнителя и/или альбом **перед отправкой в Last.fm**
(и для Now Playing, и для скробблов). Правила хранятся в
`data/state.corrections.json` (рядом с остальным состоянием, переживают рестарт).

Совпадение ищется по данным из Яндекса в двух видах:

- **название + артист** — если поле `album` не указано;
- **название + артист + альбом** — если `album` указан (приоритетнее первого).

Сравнение нечувствительно к регистру, лишним пробелам и `ё`/`е`.

Добавить правило можно двумя способами:

```
/fix
  (бот задаст вопросы: артист, название, альбом, новые значения;
   «-» — поле не менять / искать без альбома)
```

или одной командой (поля через `|` или перенос строки):

```
/fix artist: The Band | title: Song (Remastered) | new_title: Song
/fix artist: A | title: T | album: Alb | new_artist: Correct Artist
```

Поля: `artist`, `title`, обязательный для 3-го вида `album`, а также
`new_artist`, `new_title`, `new_album` (хотя бы одно из новых).
Посмотреть словарь из CLI: `ynison-scrobbler corrections`.

## CLI

```
ynison-scrobbler auth-yandex     # Device Flow Яндекса
ynison-scrobbler auth-lastfm     # desktop-auth Last.fm
ynison-scrobbler probe           # что играет сейчас (проверка Ynison)
ynison-scrobbler probe-history   # последние прослушивания из истории (fallback)
ynison-scrobbler run             # демон
ynison-scrobbler status          # краткий статус по локальным данным
ynison-scrobbler corrections     # словарь правок метаданных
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

## Деплой (CI/CD)

Каждый **push в `main`** автоматически собирает образ в GitHub Actions, публикует
в GHCR (`ghcr.io/molinre/yamusic2lastfm:sha-<short>` + `:latest`) и перезапускает
контейнер `ynison-scrobbler` на сервере по SSH. На VPS ничего не собирается.
Подробности и ручные операции — [`deploy/README.md`](deploy/README.md).

## Полезное на будущее

- **Обновить прод** — сделать push в `main` (или Actions → *CI/CD* → *Run workflow*).
  Прогресс: вкладка **Actions**; при падении контейнера workflow сам откатывает
  предыдущий образ.
- **Логи**:
  ```bash
  docker logs -f --tail 100 ynison-scrobbler
  ```
- **Диагностика внутри контейнера** (не меняет состояние):
  ```bash
  docker exec ynison-scrobbler ynison-scrobbler probe-history  # последние прослушивания
  docker exec ynison-scrobbler ynison-scrobbler probe           # что играет сейчас (Ynison)
  docker exec ynison-scrobbler ynison-scrobbler status          # наличие сессий/ключей
  ```
- **Секреты** живут только на сервере в `/root/apps/ya-music-2-lastfm`:
  `.env` и `data/yandex_session.json` (права 600; в git/образ не попадают).
  Репозитория на VPS нет — только этот каталог состояния и два скрипта:
  - записать/обновить ключи Last.fm и Telegram (ввод без эха и истории shell):
    ```bash
    cd /root/apps/ya-music-2-lastfm && ./set-secrets.sh
    ```
  - переавторизовать Last.fm (если протух `session_key`):
    ```bash
    cd /root/apps/ya-music-2-lastfm && ./auth-lastfm.sh
    ```
  - перед первым запуском бота напиши ему `/start` в Telegram, иначе `TELEGRAM_CHAT_ID` даст `chat not found`;
  - перевыпустить сессию Яндекса — команда `/reauth` в Telegram-боте (Device Flow в чате)
    или `ynison-scrobbler auth-yandex` в контейнере.
- **Секреты GitHub Actions** (один раз): `VPS_HOST`, `VPS_SSH_KEY` (приватная часть
  deploy-ключа); опционально `VPS_USER`, `VPS_APP_DIR`. Docker-токены не нужны —
  GHCR логинится `GITHUB_TOKEN`'ом из workflow.
- **Чтение статистики Last.fm через API** (`user.getInfo`, `user.getRecentTracks`) требует
  подписки Last.fm Pro (`error 33`); запись (`track.scrobble`, `track.updateNowPlaying`)
  работает без Pro и проверяется по логам контейнера.

## Разработка

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
```

## Лицензия

MIT
