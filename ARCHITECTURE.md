# Архитектура: Яндекс.Музыка → Last.fm (Ynison scrobbler daemon)

Демон на Python, который слушает поток состояния плеера Яндекс.Музыки по протоколу
**Ynison** и скробблит прослушанное в Last.fm. Работает независимо от того, на каком
устройстве играет музыка — включая **Яндекс Станцию**, т.к. она подключена к той же
Ynison-сессии аккаунта.

Целевая платформа: Linux VPS, Docker-контейнер. Сборка — GitHub Actions, публикация — GHCR,
деплой — по SSH на каждый push в `main` (см. `deploy/README.md`).

---

## 1. Почему Ynison, а не история

| Источник | Видит колонку | Точные таймстемпы | Скробблинг по правилам Last.fm |
|---|---|---|---|
| Ynison (WebSocket) | ✅ | ✅ (позиция+длительность в реальном времени) | ✅ |
| `/music-history` | ✅ | ❌ (только группировка по дням) | ⚠️ грубо |
| Chrome-плагин | ❌ | ✅ | ✅ |

Ynison — единственный источник, который одновременно покрывает «колонку» и даёт данные,
достаточные для детерминированного скробблинга.

---

## 2. Общая схема

```
  ┌─────────────┐   Ynison WS (protobuf)   ┌──────────────────────────┐
  │ Яндекс      │◀────────────────────────▶│                          │
  │ Музыка      │  состояние плеера        │   ynison-scrobbler       │
  │ (аккаунт)   │  реального времени       │   (Python-демон)         │
  └─────────────┘                          │                          │
        ▲                                  │  ┌────────────────────┐  │
        │ REST (только resolve artist)     │  │ playback tracker   │  │
        └──────────────────────────────────│  │ + Last.fm rules    │  │
                                           │  └─────────┬──────────┘  │
                                           │            │ scrobble    │
                                           │  ┌─────────▼──────────┐  │
                                           │  │ SQLite (state/q)   │  │
                                           │  └─────────┬──────────┘  │
                                           └────────────┼─────────────┘
                                                        │ HTTPS (signed)
                                                        ▼
                                                 ┌─────────────┐
                                                 │  Last.fm    │
                                                 └─────────────┘
```

Поток данных:
1. OAuth Яндекса → `access_token` (+ `refresh_token`) → `yandex-music-api`.
2. `YnisonClient(token).on_state(...)` — на каждое изменение состояния.
3. Трекер решает: обновить Now Playing / накопить время / заскробблить / проигнорировать.
4. Запись в SQLite (дедуп + очередь ретраев).
5. Отправка в Last.fm (`track.updateNowPlaying`, `track.scrobble`).

---

## 3. Модули

```
ynison-scrobbler/
├── pyproject.toml
├── README.md
├── .env.example
├── src/ynison_scrobbler/
│   ├── __main__.py          # entrypoint, запуск демона
│   ├── config.py            # загрузка .env, валидация
│   ├── yandex/
│   │   ├── auth.py          # device flow / refresh, хранение токена
│   │   └── client.py        # обёртка: YnisonClient + tracks() + кэш артистов
│   ├── trackers/
│   │   └── playback.py      # state machine: now-playing / аккумуляция / scrobble
│   ├── lastfm/
│   │   ├── client.py        # подпись md5 (api_sig), scrobble/nowplaying, ретраи
│   │   └── auth.py          # desktop auth → session_key
│   ├── storage/
│   │   ├── db.py            # SQLite, миграции
│   │   └── models.py        # dataclasses: PlayEvent, ScrobbleQueueItem
│   └── util/logging.py
├── tests/
│   ├── test_tracker.py      # логика порогов 50%/4min, дедуп
│   ├── test_lastfm_sig.py   # корректность подписи
│   └── test_config.py
├── .github/workflows/
│   └── ci-cd.yml            # test → build/push (GHCR) → deploy по SSH
└── deploy/
    ├── Dockerfile           # образ для прода (GHCR)
    ├── README.md            # CI/CD, ручные операции
    ├── auth-lastfm.sh
    └── set-secrets.sh
```

---

## 4. Ключевая логика: Ynison → событие прослушивания

### 4.1 Что приходит в Ynison

Из `PutYnisonStateResponse`:
- `player_state.player_queue.current_playable_index` + `playable_list` → текущий `Playable`;
- `Playable`: `playable_id` (= track_id), `album_id_optional` (= album_id),
  `playable_type` (TRACK / INFINITE / VIDEO_CLIP / LOCAL_TRACK), `title`,
  `playback_action_id_optional` (ID действия; **может совпадать у разных треков**,
  поэтому ключ проигрывания = `track_id:action_id`);
- `player_state.status`: `progress_ms`, `duration_ms`, `paused`, `playback_speed`,
  `version.timestamp_ms` — **`progress_ms` уже актуальный** на момент фрейма;
  между редкими фреймами позиция дорастает по часам (`(now - received_at) * speed`),
  а не через `version.timestamp_ms` (иначе двойной счёт). Фреймы приходят только
  на события, поэтому порог дополнительно проверяется периодическим тиком;
- `active_device_id_optional` + `devices` → какое устройство реально играет
  (в т.ч. `SMART_SPEAKER` для Станции).

### 4.2 Резолв метаданных

Ynison **не содержит исполнителя**, поэтому:
- по `(playable_id, album_id)` запрашиваем `client.tracks([...])` один раз;
- извлекаем `artists[].name`, `title`, `duration_ms`, `album` → нормализуем в `TrackMeta`;
- кладём в LRU-кэш (in-memory + таблица `track_cache` в SQLite, TTL/вечный).

### 4.3 State machine одного проигрывания

Событие идентифицируется по `key = playback_action_id_optional or (track_id, started_at)`.

```
idle ──(playing track, not paused)──▶ tracking
tracking:
  на each state:
    listened_ms = max(listened_ms, progress)   # монотонно, учёт seek назад
    now_playing отправлен? (сразу при старте трека/снятия паузы)
  threshold = min(0.5 * duration_ms, 240_000) and >= 30_000
  if listened_ms >= threshold:  ──▶ SCROBBLE (timestamp = started_at)
tracking ──(трек сменился, новый playable_id)──▶ finalize → flush
tracking ──(пауза > GRACE)──► держим, не финализируем
tracking ──(INFINITE/AD/VIDEO_CLIP/LOCAL_TRACK)──► игнор/не скробблим
```

Правило Last.fm:
> скроббл, если прослушано ≥ 50% длительности, либо ≥ 4 минут (для длинных треков),
> при этом минимум 30 секунд.

`timestamp` = **момент начала** реального проигрывания (Unix, seconds).
Для трека ≤ 30с — не скробблим.

### 4.4 Дедупликация

- Первичный ключ события — `playback_action_id_optional` (уникален на проигрывание).
- Вторичная защита — таблица `scrobbles` с `UNIQUE(action_id)` и `UNIQUE(artist,title,timestamp)`.
- Повторная доставка того же state не создаёт второй скроббл.

---

## 5. Last.fm

### 5.1 Авторизация (один раз)
- Создать API account (`api_key` + `shared_secret`).
- Desktop-flow: `auth.getToken` → пользователь подтверждает →
  `auth.getSession` → `session_key` сохраняется в БД/`.env`.

### 5.2 Подпись и методы
- `api_sig` = `md5(отсортированные key+value + secret)`, `format=json`.
- `track.updateNowPlaying` — при старте/смене трека (best-effort, ошибки не критичны).
- `track.scrobble` — пакетно (batching), с ретраями.
- Батчинг: накапливать до N (напр. 50) или до таймаута; Last.fm ограничивает частоту
  запросов → вежливая пауза между вызовами.

### 5.3 Rate-limit и надёжность
- Все вызовы через очередь в SQLite: `status ∈ {pending, sent, failed, dead}`.
- Экспоненциальный backoff; `dead` — после лимита попыток + лог.
- Идемпотентность: `timestamp` фиксирован, повтор не создаёт дубль (Last.fm отбрасывает
  идентичные timestamp).

---

## 6. Хранилище (SQLite)

```sql
track_cache(track_id PK, album_id, title, artist, duration_ms, updated_at)

play_events(
  action_id TEXT PRIMARY KEY,          -- playback_action_id
  track_id, title, artist, duration_ms,
  device_title, device_type,
  started_at INTEGER,                  -- unix, момент старта
  listened_ms INTEGER,
  state TEXT                           -- tracking | scrobbled | skipped
)

scrobbles(
  id INTEGER PK,
  action_id TEXT UNIQUE,
  artist, title, album, duration,
  timestamp INTEGER,
  status TEXT,                         -- pending | sent | failed | dead
  attempts INTEGER DEFAULT 0,
  last_error TEXT,
  UNIQUE(artist, title, timestamp)
)
```

---

## 7. Авторизация Яндекса

- Предпочтительно **OAuth Device Flow** (`yandex-music[ynison]` поддерживает
  `client.device_auth()`), токен сохраняется в файл/`.env` c правами 600.
- `access_token` живёт ограниченно → храним `refresh_token`, обновляем проактивно;
  при `YnisonUnauthorizedError` — refresh или повторный device-flow.
- Токен и Last.fm ключи — **вне git**, только в `.env` на сервере (`--env-file`, права 600).

---

## 8. Устойчивость (24/7 на VPS)

- Ynison-клиент сам переподключается; отдельно ловим `YnisonUnauthorizedError`,
  `YnisonDeviceDisplacedError` (значит где-то запущен второй экземпляр с тем же device_id).
- `device_id` фиксируем (детерминированный) — повторный запуск не плодит устройства.
- Graceful shutdown: досылаем очередь, закрываем WS.
- Docker `--restart unless-stopped`; при падении после деплоя CI откатывает предыдущий образ.
- Health: heartbeat-строка в лог + (опц.) маленький HTTP `/healthz`.

---

## 9. Конфиг (.env)

```env
YANDEX_TOKEN=
YANDEX_REFRESH_TOKEN=
LASTFM_API_KEY=
LASTFM_API_SECRET=
LASTFM_SESSION_KEY=
DB_PATH=/var/lib/ynison-scrobbler/state.db
MIN_LISTEN_MS=30000
SCROBBLE_PERCENT=50
LONG_TRACK_CUTOFF_MS=240000
DEVICES_ALLOWLIST=            # пусто = все устройства (вкл. SMART_SPEAKER)
SKIP_LOCAL_TRACKS=1
LOG_LEVEL=info
```

`DEVICES_ALLOWLIST` позволяет скробблить только с колонки, если нужно.

---

## 10. Этапы реализации

1. **Скелет + авторизация**: `config`, Yandex device-flow, Last.fm desktop-auth,
   сохранение секретов. CLI для первичной настройки.
2. **Probe-скрипт**: подписка на Ynison, печать «сейчас играет: artist — title —
   device: Станция». Проверка на реальном железе (важно подтвердить, что Станция видна).
3. **Track resolver**: `tracks()` + кэш, нормализация исполнителей.
4. **Playback tracker**: state machine, пороги, дедуп по action_id. Покрыть юнит-тестами.
5. **Last.fm client**: подпись, now-playing, scrobble, очередь+ретраи (с тестами подписи).
6. **SQLite** + восстановление состояния после рестарта.
7. **Deploy**: GitHub Actions → GHCR → SSH-деплой на VPS на каждый push в `main`.
8. **Наблюдаемость**: структурные логи, метрики (кол-во скробблов/ошибок).

---

## 11. Риски и открытые вопросы

- **Исполнитель не в Ynison** → доп. REST-запрос на трек (кэшируется; нагрузка минимальна).
- **Станция как active device**: нужно подтвердить на реальных данных, что при игре на
  колонке `active_device_id` указывает на `SMART_SPEAKER` (probe-скрипт из п.2).
- **Реклама/шоты Алисы** вставляются в очередь (`player_queue_inject_optional`,
  `ALICE_SHOT/AD`) → фильтруем, не скробблим.
- **Радио/нейромузыка (INFINITE)**: `duration_ms = 0` → порог 50% неприменим;
  скробблим по факту смены трека после ≥30с (конфигурируемо/выключаемо).
- **Локальные файлы (LOCAL_TRACK)** — по умолчанию не скробблим.
- **Токены и приватность** — никаких секретов в логах, файлы с правами 600.
