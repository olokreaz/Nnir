# 09. Разработка

Как поднять проект локально, что чем собирается, какие соглашения приняты и что
проверить перед коммитом.

## 1. Тулчейн

| Инструмент | Версия | Для чего |
|---|---|---|
| Docker + Compose v2 | 24+ | основной способ запуска |
| Go | 1.27 | сервис `data` |
| Node.js | 22 | Angular, SSR |
| npm | 12 | зависимости фронта |
| Python | 3.12 | «мозг» |
| ffmpeg / ffprobe | любые свежие | нужны только внутри data (в образе) |
| aria2c | свежий | внутри образа data |

Локально без Docker нужны Go, Node, Python и PostgreSQL 17; ffmpeg/aria2 — по
желанию (без них скачивание и HLS работать не будут).

## 2. Запуск через Docker (рекомендуется)

```bash
./start.sh
# или
docker compose build && docker compose up -d
docker compose logs -f
```

Первый запуск после разделения баз — миграция старой SQLite (если она была):

```bash
docker compose run --rm -v it_api-data:/legacy:ro data \
  nnir-migrate -sqlite /legacy/data.db -posters /legacy/posters -media /srv/media
```

Секреты: один файл `../secrets.env` вне репозитория (ключи TMDB/КП/OMDB,
`NNIR_DATA_TOKEN`, доступ к Postgres); в `it/.env` лежит симлинк на него,
поэтому compose подхватывает его как обычный `.env`.

## 3. Локальный запуск без Docker

### 3.1 Базы

Поднять только Postgres:

```bash
docker run -d --name nnir-pg -p 5432:5432 \
  -e POSTGRES_USER=nnir -e POSTGRES_PASSWORD=nnir -e POSTGRES_DB=nnir \
  postgres:17-alpine
createdb -h 127.0.0.1 -U nnir nnir_media   # вторая логическая база
```

### 3.2 data

```bash
cd data
export NNIR_MEDIA_DB_URL='postgres://nnir:nnir@127.0.0.1:5432/nnir_media?sslmode=disable'
export NNIR_DATABASE_URL=''            # не нужен: core обслуживает мозг
export NNIR_DATA_TOKEN='dev-token'
export NNIR_BRAIN_URL='http://127.0.0.1:8000'
export NNIR_STREAMS="$PWD/.dev/streams"
export NNIR_MEDIA_DIR="$PWD/.dev/media"
export NNIR_TORRENT=0                  # без aria2, если его нет
go run ./cmd/nnir-data
```

Схемы применятся на старте. Для торрентов нужен `aria2c` в `PATH` (или
`NNIR_ARIA2_SPAWN=0` и внешний демон).

### 3.3 api

```bash
cd backend
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

export NNIR_DATA_URL='http://127.0.0.1:8100'
export NNIR_DATA_TOKEN='dev-token'
export NNIR_CORE_DB_URL='postgres://nnir:nnir@127.0.0.1:5432/nnir?sslmode=disable'
export REDIS_URL=''                    # кеши не обязательны
export NNIR_TMDB_TOKEN=...             # из ../secrets.env
export NNIR_KP_KEY=...
export NNIR_OMDB_KEY=...

uvicorn app:app --reload --port 8000
```

`--reload` подхватывает правки `app.py`, но не перечитывает env — после смены
переменных перезапустить.

### 3.4 web

```bash
cd site
npm ci
npm start          # ng serve, CSR-режим на :4200
```

Для проверки SSR:

```bash
npm run build
NNIR_API_BASE=http://127.0.0.1:8000 PORT=4000 node dist/site/server/server.mjs
curl -s localhost:4000/ | grep -c title-card   # рендер серверный
```

В dev-режиме (`ng serve`) запросы идут на относительный `/api`, прокси нет —
удобнее запускать через compose либо указать `proxy.conf` (сейчас не
предусмотрен). SSR-проверки делаются собранным сервером.

### 3.5 Полный стенд без Docker

nginx не обязателен: браузер может ходить на Node (`:4000`), который сам
проксирует `/api` и `/posters` на `NNIR_API_BASE`. Для этого `NNIR_API_BASE`
должен указывать на api (`http://127.0.0.1:8000`), а не на nginx.

## 4. Тесты и проверки

```bash
make test                 # go test ./... + ng build
cd data && go test ./...  # только Go
cd site && npx ng build   # только фронт (проверка типов и шаблонов)
```

Что покрыто (см. [03-data-service.md](03-data-service.md#12-тесты)):

- разбор серий и выбор файла;
- переписывание HLS-плейлистов (сегменты, ключи, аудиогруппы);
- белый список путей HLS;
- админские 404 и 401 на стриме;
- главы WebVTT, `BrowserPlayable`;
- pbkdf2-совместимость.

Фронт: `npx ng test` (Vitest, `app.spec.ts`) — точечная проверка, в `make test`
не входит.

Интеграционная проверка «глазами»:

```bash
curl -s localhost:8080/api/health | jq
curl -s localhost:8080/ | grep -c 'title-card'
curl -s -D- -o /dev/null -H 'Range: bytes=0-1023' \
  "localhost:8080/api/stream/<id>?token=<token>"
```

## 5. Соглашения кода

- **Комментарии — «почему», а не «что».** В проекте принято объяснять причину
  решения и грабли (например, почему `$http_host`, почему `on idle`, почему
  снимок каталога в памяти). Это самая ценная часть кода — не удалять при
  рефакторинге.
- **Один писатель на базу.** Новый код в `api` не пишет в `nnir_media`, новый
  код в `data` — в `nnir_core`.
- **Контракт важнее реализации.** Публичные пути и формы ответов сохраняются
  при переезде ручек между сервисами; фронт и nginx не должны меняться.
- **Никаких ключей в коде и git.** Только `secrets.env` вне репозитория
  (в контейнеры — через env_file).
- **Русские тексты ошибок** — их видит пользователь; технические детали идут в
  логи.
- **Идемпотентность.** Миграции, фоновые циклы, повторные запросы не должны
  ломать состояние.
- **Стиль Go** — `gofmt`, `go vet`; ошибки через `errors.Is`, контекст везде.
- **Стиль Angular** — standalone-компоненты, signals, `inject()`, ленивые
  маршруты, никакого прямого `window`/`localStorage` без `browser-globals`.

## 6. Куда добавлять код

### Новый публичный эндпоинт «мозга»

1. Ручка в `backend/app.py` (секция по домену).
2. Если нужна сессия — `_session_user`/`current_user`; если админ —
   `admin_user` (404 чужим).
3. Если нужны данные data — метод в `backend/data_client.py`.
4. Если ручку вызывает фронт — сервис в `site/src/app/services/`.
5. nginx: если путь должен идти в data, добавить `location` **до** общего
   `/api/` (nginx выбирает самый точный префикс/регексп).
6. Документация: [06-api.md](06-api.md).

### Новый внутренний эндпоинт data

1. `mux.HandleFunc("METHOD /internal/...", s.requireInternal(s.iHandler))` в
   `data/internal/api/api.go`.
2. Обработчик в `internal.go` (или новом файле пакета).
3. Метод-клиент в `backend/data_client.py`.
4. Тест в `data/internal/api/*_test.go`, если поведение нетривиальное.

### Новая таблица

- Домен «мозга» → `data/internal/db/schema.sql` + функции в
  `backend/core_db.py`/`core_catalog.py`.
- Домен data → `data/internal/db/media_schema.sql` + `MediaStore`/`Tasks`.
- Только `CREATE TABLE IF NOT EXISTS` и `ALTER … IF NOT EXISTS`; удаление полей
  — отдельным осознанным шагом.

### Новый внешний источник

1. Модуль `backend/<source>.py` с функциями `available()`, `search_sync()`,
   `to_title()` по образцу `tmdb.py`/`shikimori.py`.
2. Подключение в `app.py` (обогащение) и/или `discover.py` (ночные запросы).
3. Ключ — env, добавить в `.env.example`/документацию.

### Новая страница фронта

1. Компонент в `site/src/app/pages/...` (standalone, lazy).
2. Маршрут в `app.routes.ts` + режим в `app.routes.server.ts` (Server или
   Client — осознанно).
3. Guard, если страница личная/админская.
4. Ссылка в `app.html` (меню/шапка), если нужна навигация.

## 7. Отладка

### API

```bash
curl -s localhost:8080/api/titles/kuhnya | jq
docker compose logs -f api
```

FastAPI не включает `/docs` по умолчанию в этом проекте — контракт в
[06-api.md](06-api.md). При необходимости `app = FastAPI(...)` уже поддерживает
Swagger: добавить `docs_url` не требуется, он включён по умолчанию на `/docs`,
если порт доступен напрямую.

### data

```bash
docker compose logs -f data
docker exec -it nnir-data sh
# внутри: ffprobe, aria2c, ls /srv/streams
```

JSON-логи: `NNIR_LOG_LEVEL=debug` для подробностей.

### SQL

```bash
docker exec -it nnir-postgres psql -U nnir -d nnir
docker exec -it nnir-postgres psql -U nnir -d nnir_media
```

### Фронт

- SSR-ошибки видны в логах `web` (`docker compose logs web`);
- гидратация: вкладка Console, ищите `NG0500`/`NG0505`;
- размер бандла: `npx ng build --stats-json` + `source-map-explorer`.

## 8. Стадии проекта и теги

| Стадия | Что сделано | Тег |
|---|---|---|
| ПР1 | статические страницы, вёрстка, навигация | `v1-pr1` |
| ПР2 | Angular, модели, внешний источник (`catalog.json`) | `v2-pr2` |
| ПР3 | FastAPI + Postgres, реальные данные | `v3-pr3` |
| ПР4 | развёртывание, CI, бэкапы | `v4-pr4` (по готовности) |

Отметить стадию:

```bash
git add -A
git commit -m "ПР4: ..."
git tag -a v4-pr4 -m "ПР4: ..."
git push origin HEAD --tags
```

`make release TAG=v4-pr4` дополнительно прогоняет тесты и пушит тег; CI соберёт
образы.

## 9. Легаси и служебные каталоги

| Путь | Что это |
|---|---|
| `sites/`, `assets/` | статический прототип ПР1, в сборке не участвует |
| `site/public/catalog.json` | снимок каталога для ПР2 |
| `backend/data.db`, `backend/.venv` | локальные артефакты, в git не входят |
| `tools/tailwindcss` | локальный бинарь Tailwind CLI, в git не входит |
| `.archify/` (в родительском каталоге) | артефакты генерации диаграмм |
| `docs/` | эта документация |

## 10. Частые проблемы разработки

| Симптом | Причина / решение |
|---|---|
| `npm ci` падает на postinstall | нужен Node 22; проверить `node -v` |
| Angular ругается на `allowedHosts` | стенд открыт по IP/домену; в dev — `"*"`, в проде — конкретные хосты |
| SSR пустой HTML | `NNIR_API_BASE` не задан или указывает на недоступный адрес |
| `ECONNREFUSED` в логах web | api не стартовал или неверный `NNIR_API_BASE` |
| Go: `no required module provides package` | `go mod download` в `data/` |
| Python: `asyncpg` не ставится | нужен Python 3.12 и build-зависимости; проще venv |
| `nnir-data` падает на старте | не задана ни одна база (`NNIR_MEDIA_DB_URL`/`NNIR_DATABASE_URL`) |
| HLS не собирается локально | нет ffmpeg в `PATH` или `NNIR_HLS=0` |
| Изменения в `nginx.conf` не видны | `nginx -s reload` (см. 08) |
| Правки env не подхватились | перезапустить контейнер/uvicorn |
| `git status` показывает `backend/data.db` | файл должен быть в `.gitignore`; не коммитить |

## 11. Что почитать дальше

- `README.md` в корне — история решений, замеры, «грабли» по стадиям.
- `docs/ARCH-SPLIT.md` — почему и как разделялись базы, состояние переезда.
- `deploy/PROD.md` — план «до прода» и выбор инструментов.
- `deploy/README.md` — разнесённый стенд по шагам.
- `CLAUDE.md`/`AGENTS.md` — если есть локальные инструкции для агентов.
