# 01. Архитектура

Документ описывает систему целиком: из каких процессов она состоит, где
проходят границы, как запрос доходит до нужного сервиса, какие бывают
топологии развёртывания и почему решения приняты именно такие.

- Интерактивная карта компонентов: [diagrams/architecture-overview.html](diagrams/architecture-overview.html)
- Поток заказа: [diagrams/order-sequence.html](diagrams/order-sequence.html)
- Схема БД: [diagrams/database-erd.html](diagrams/database-erd.html)

## 1. Что делает система

Пользовательский сценарий:

1. Открывает каталог. Сервер отдаёт HTML с лентами и карточками (SSR), браузер
   гидрирует страницу.
2. Ищет тайтл. Поиск идёт по каталогу в памяти «мозга», при промахе — в OMDB и
   Shikimori; найденные внешние карточки кешируются.
3. Открывает страницу тайтла: описание, кадры, похожие, «где скачать» (поиск по
   rutor / TPB / nyaa / eztv).
4. Регистрируется / входит. Сессия — HttpOnly-cookie `nnir_token`.
5. Ставит заказ: «мозг» выбирает лучшую раздачу, пишет строку заказа в core и
   создаёт задачу в `data`.
6. `data` качает magnet через aria2, раскладывает серии, делает превью,
   браузерную копию и HLS.
7. Плеер на `/watch/{order}?episode=N` играет файл через `/api/stream/...` с
   Range или HLS; прогресс сохраняется в `watch_progress`.
8. Админ видит дашборд, историю заказов, пользователей, может одобрять тяжёлые
   заказы и сбрасывать кеши.

## 2. Компоненты

| Компонент | Код | Роль | Состояние |
|---|---|---|---|
| `web` | `site/`, `Dockerfile` | Angular 22 SSR: HTML на каждый запрос, статика, прокси `/api` и `/posters` | кеш сборки, никакого доменного состояния |
| `api` («мозг») | `backend/`, `backend/Dockerfile` | внешние источники, каталог, поиск, торренты, заказы, авторизация, админка, статистика | stateless; кеш каталога в памяти, кеши в Redis |
| `data` | `data/`, `data/Dockerfile` | Postgres-доступ, файлы, загрузка aria2, ffmpeg, стриминг, артефакты | владелец `nnir_media` и каталогов `/srv/media`, `/srv/streams` |
| `postgres` | `postgres:17-alpine` | две логические базы: `nnir` (core) и `nnir_media` | постоянный том `pgdata` |
| `redis` | `redis:7-alpine` | кеши поиска (25 мин), аниме (6 ч), раздач (20 мин), похожих (6 ч) | эфемерный, `allkeys-lru`, 64 МБ |
| `nginx` | `nginx.conf` | единственная точка входа: gzip, кеш-заголовки, маршрутизация | конфиг монтируется read-only |

### Почему три сервиса, а не один

- **Разные требования к ресурсам.** `data` нужен ffmpeg (все ядра на HLS) и
  диск; `api` — только сеть и немного CPU; `web` — Node-процесс с SSR.
  Раздельные образы позволяют выключить HLS на слабом хосте или унести `data`
  на машину с диском.
- **Разные циклы изменений.** Фронтенд пересобирается часто, Go-сервис — редко.
  Три образа обновляются независимо.
- **Явные границы.** «Мозг» не может случайно прочитать чужую таблицу: у него
  нет DSN к `nnir_media`, а у `data` — к `nnir_core`. Всё, что пересекает
  границу, видно в HTTP-контракте.

### Что где живёт

```
it/
├── site/                  Angular-приложение
│   ├── src/app/{pages,components,services,models,guards}
│   ├── src/server.ts      Express: SSR + прокси /api, /posters
│   └── public/{img,fonts,catalog.json}
├── backend/               FastAPI-«мозг»
│   ├── app.py             маршруты, обогащение, поиск, заказы, админка
│   ├── core_db.py         asyncpg к nnir_core: сессии, каталог, статистика
│   ├── core_catalog.py    каталог, external_titles, журнал наполнения, заказы
│   ├── data_client.py     HTTP-клиент data (X-Data-Token)
│   ├── discover.py        ночные запросы к TMDB/КП/Shikimori/OMDB
│   ├── trackers.py        адаптеры rutor/TPB/nyaa/eztv + DoH
│   ├── tmdb.py, kinopoisk.py, omdb.py, shikimori.py, wikidata.py
│   └── passwd_compat.py   pbkdf2 как в Go, чтобы старые пароли работали
├── data/                  Go-сервис данных
│   ├── cmd/nnir-data      HTTP-сервер + воркеры
│   ├── cmd/nnir-migrate   перенос старой SQLite
│   └── internal/
│       ├── api/           маршруты, стриминг, админ-файлы, jobs
│       ├── db/            Store (core), MediaStore, Tasks, Jobs, схемы
│       ├── media/         ffprobe/ffmpeg: кодеки, главы, превью, HLS
│       ├── torrent/       aria2 RPC, воркер, peek, разбор серий
│       ├── config/        всё из env
│       └── passwd/        pbkdf2 (совместимость)
├── deploy/                разнесённый стенд, systemd, скрипты
├── nginx.conf             маршрутизация и сжатие
├── docker-compose.yml     один хост: postgres, redis, data, api, web, nginx
├── Dockerfile             сборка Angular → Node SSR
├── Makefile, start.sh     быстрые команды
└── docs/                  эта документация
```

## 3. Границы и контракты

### `api` → `data`

Все вызовы идут на `NNIR_DATA_URL` с заголовком `X-Data-Token` (общий секрет).
Полный список — в [06-api.md](06-api.md#4-внутренний-api-data-internal).
Ключевые:

```
POST /internal/orders                 создать задачу по заказу
PATCH /internal/orders/{id}           статус/прогресс/magnet
DELETE /internal/tasks/{id}           прекратить качать и удалить файлы
GET  /internal/tasks?ids=…            состояние задач (слияние с core)
GET  /internal/stats                  диск и очередь ffmpeg
GET  /internal/peek, PUT /internal/peek   кеш «заглянуть в раздачу»
POST /internal/assets/fetch           скачать постер/кадр на диск data
POST /internal/torrent/peek           метаданные magnet через aria2
POST /internal/jobs                   поставить превью/webcopy/HLS
```

### `data` → `api`

Единственный обратный вызов — проверка сессии:

```
GET /internal/session   (Authorization: Bearer <token>, X-Data-Token)
```

Нужен, чтобы `data` не держал соединение с `nnir_core` ради прав на стрим.
Если «мозг» недоступен, `data` отвечает 401 (в переходном режиме может упасть
на свою таблицу `sessions`, если задан `NNIR_DATABASE_URL`).

### `web` → `api`

Node-сервер SSR проксирует `/api` и `/posters` на `NNIR_API_BASE` (в compose —
`http://nginx`, чтобы серверный рендер видел ту же маршрутизацию, что браузер).

### Браузер → nginx

Один origin, относительные пути, cookie `nnir_token`, `?token=` для медиа.

## 4. Маршрутизация nginx

nginx — не «просто прокси»: он разводит префиксы по трём апстримам, сжимает
ответы, ставит кеш-заголовки и прокидывает `X-Forwarded-*`.

| Location | Upstream | Зачем |
|---|---|---|
| `= /api/favorites`, `/api/comments`, `/api/watch`, `/api/activity` | api | домен «мозга» |
| `~ ^/api/titles/[^/]+/like$` | api | лайк = избранное |
| `= /api/orders`, `~ ^/api/orders/[^/]+$` | api | список/создание/отмена |
| `~ ^/api/admin/(users\|stats)` | api | пользователи, дашборд, история |
| `= /api/admin/orders`, `~ ^/api/admin/orders/[^/]+$`, `…/(approve\|reject)$` | api | чтение и модерация |
| `~ ^/api/admin/orders/[^/]+/webcopy$`, `= /api/admin/upload` | data | операции с файлами |
| `/api/auth/` | api | регистрация, вход, `me` |
| `/api/stream/` | data | Range, HLS, превью, главы (буферизация выключена) |
| `/posters/`, `/media/` | data | артефакты, `expires 7d` |
| `/api/` (остальное) | api | каталог, поиск, торренты, discover |
| `/internal/` | — | `return 404` |
| `/` | web | SSR и статика |

Подробности и «грабли» — в [07-deployment.md](07-deployment.md#4-nginx).

## 5. Домены данных

Система разделена на два логических домена. Подробная схема — в
[04-database.md](04-database.md).

```
nnir_core (владелец — api)                nnir_media (владелец — data)
├── users, sessions                       ├── download_tasks
├── titles, external_titles               ├── media_files
├── favorites, comments                   ├── media_jobs
├── watch_progress, activity              ├── artifacts
├── orders                                ├── assets
├── discover_seen, discover_runs          └── torrent_peek_cache
├── media_jobs (историческая копия)
└── stats_snapshots (создаёт api)
```

Правило: **один писатель на базу**. `api` не пишет в `nnir_media`; `data` не
пишет в `nnir_core`. Единственное исключение — историческая `media_jobs` в core,
которая больше не используется как очередь.

## 6. Топологии

### 6.1 Один хост (по умолчанию)

`docker-compose.yml`: postgres, redis, data, api, web, nginx. Наружу только
`8080`. Тома: `pgdata`, `media`, `streams` (или bind через `NNIR_STREAMS_DIR`).

### 6.2 Две машины (`deploy/`)

```
storage (слабый хост, диск)                 edge (главная машина)
├── postgres                                ├── redis
└── data  ── файлы, база, стриминг          ├── api  ──HTTP──┐
                                            ├── web (SSR)    │ NNIR_DATA_URL
                                            └── nginx ───────┴──► storage:8100
                                                 ↑ браузер
```

`data` — самодостаточная коробка: переезжает целиком, `api`/`web` меняют только
адрес. Порядок переезда, firewall и откат — в `deploy/README.md`, план «до
прода» — `deploy/PROD.md`.

## 7. Потоки выполнения

### 7.1 Первый кадр страницы (SSR)

```
GET /title/kuhnya
  → nginx → web:4000
  → Angular SSR: TitleDetailComponent
      → HttpClient GET http://nginx/api/titles/kuhnya      (ssrApiOrigin)
      → nginx → api → снимок каталога в памяти
  → HTML с карточками и <script id="ng-state"> (transfer cache)
  → браузер гидрирует; GET /api/... из кеша не повторяются
```

Сессия в SSR: `ssrCookieInterceptor` копирует входящий `Cookie` в серверные
вызовы API, поэтому шапка сразу знает имя пользователя.

### 7.2 Заказ и скачивание

```
браузер → POST /api/orders {titleId, episode, magnet?}
  → api: выбор раздачи (torrents → rank → season/year)
  → INSERT orders (nnir_core, status queued|pending_approval)
  → POST /internal/orders → data: INSERT download_tasks (nnir_media)
  → ответ {order, started, awaiting}

data worker (горутина):
  ClaimQueuedOrder (SKIP LOCKED) → aria2 AddMagnet → опрос tellStatus
  → progress в download_tasks → по завершении: DetectEpisodes, remux mp4,
    превью, EnqueueJob(preview|webcopy|hls)
  → status ready, files[] в задаче

api: GET /api/orders → строки core + GET /internal/tasks → слияние
```

Полная диаграмма — [diagrams/order-sequence.html](diagrams/order-sequence.html).

### 7.3 Просмотр

```
/watch/{order}?episode=2
  → плеер (VidStack + hls.js) → GET /api/stream/{order}?episode=2&token=…
  → nginx (buffering off) → data:
      orderByIDOwner → проверка владельца через api /internal/session
      orderFilePath → ServeContent (Range/206) или HLS master
  → прогресс: POST /api/watch → nnir_core.watch_progress
```

## 8. Отказоустойчивость и режимы деградации

| Что упало | Последствие | Поведение |
|---|---|---|
| `data` | нет стримов, заказов, файлов | `api` отвечает `/api/health` с `data:false`; каталог и поиск работают |
| `api` | нет входа, заказов, каталога | `data` не может проверить сессию → 401 на стримах; UI показывает ошибки |
| Redis | нет кешей | поиск и раздачи идут «вживую», медленнее, но работают |
| Postgres | всё, что читает БД | `api` отдаёт 503 на доменные ручки, health остаётся `ok` |
| ffmpeg/aria2 | нет скачивания/конвертации | заказ падает с понятной ошибкой в `error` |
| nginx | сайт недоступен | — |

Рестарты: `restart: unless-stopped` у всех контейнеров, healthcheck-и у
postgres, data, api, web, nginx. Очереди в Postgres переживают рестарт;
`RequeueStale` возвращает в очередь задачи, застрявшие в `downloading`/`remuxing`.

## 9. Производительность

- **Размер бандла.** Стартовый JS после ленивых маршрутов — 453 КБ вместо 860 КБ
  (109 КБ gzip). VidStack (~233 КБ) вынесен в чанк плеера.
- **SSR-кеш.** `withHttpTransferCacheOptions` переносит GET-ответы в браузер;
  `/api/*` из кеша исключён, чтобы анонимный 401 не «разлогинивал» после
  гидратации.
- **Снимок каталога.** `api` держит каталог в памяти и обновляет раз в 20 с —
  каталог, жанры и поиск не ходят в БД на каждый запрос.
- **Кеши Redis.** Поиск 25 мин, Shikimori 6 ч, раздачи 20 мин, похожие 6 ч.
- **ffmpeg.** `NNIR_JOB_WORKERS=2` по умолчанию; на слабом CPU ставят 1 и
  `NNIR_HLS=0`.
- **nginx.** gzip 6 для текста, `expires 7d` для `/posters/` и `/media/`,
  `proxy_buffering off` для стримов.

## 10. Безопасность (в рамках учебного проекта)

- Сессия — HttpOnly-cookie + Bearer для совместимости; пароли — pbkdf2-sha256,
  100 000 итераций, соль 8 байт (`hex(salt)$hex(hash)`), одинаково в Go и Python.
- Внутренние ручки `data` закрыты `X-Data-Token`; nginx отдаёт `/internal/` как
  404.
- Админка не подтверждает себя: чужим и анонимам и API, и страницы отвечают 404.
- Бан гасит все сессии пользователя.
- Загрузка архивов ограничена 64 МБ; распаковка проверяет пути (zip-slip).
- Пути HLS и `/media/` валидируются: только известные имена и одна папка
  варианта, без выхода из `/srv/streams`.
- TLS в текущем стенде нет; план — Caddy или nginx + certbot
  ([07-deployment.md](07-deployment.md#8-tls)).

## 11. Что дальше

Направления, которые архитектура уже допускает без переделки:

- вынести `data` на отдельный хост (готово в `deploy/`);
- включить TLS и HTTP/2 на краю;
- заменить Redis на что-то ещё (интерфейс — только `get/set/scan_iter`);
- добавить второго писателя в каталог (сейчас правило «один писатель» строгое);
- собрать полноценный CI/CD: образы уже собираются по тегу `v*`.
