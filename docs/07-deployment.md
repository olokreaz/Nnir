# 07. Развёртывание

Стенд рассчитан на один хост с Docker (по умолчанию), но готов к разнесению на
две машины. Ниже: быстрый запуск, состав контейнеров, все переменные, nginx,
Dockerfile-ы, разнесённый стенд, автозапуск, бэкапы, CI и TLS.

## 1. Быстрый запуск

```bash
./start.sh
```

Что делает скрипт:

1. Если сессия не видит docker, но пользователь в группе `docker` — перезапускает
   себя через `newgrp docker`.
2. `docker compose build` (data, api, web).
3. Если задан `NNIR_STREAMS_DIR` — создаёт каталог и монтирует его; иначе
   скачивания идут в том `it_streams`.
4. На первом запуске после разделения подсказывает команду миграции SQLite.
5. `docker compose up -d`, печатает статус и адрес.

Вручную:

```bash
docker compose build data api web
docker compose up -d
docker compose ps
```

Сайт: `http://localhost:8080`. Наружу опубликован только nginx.

Требования: Docker 24+ и Compose v2; для сборки — ~2 ГБ диска и интернет
(npm, go mod). На слабом хосте образы лучше собирать на другой машине и
перевозить (`deploy/scripts/export-images.sh`).

## 2. Контейнеры

| Сервис | Образ / сборка | Порты | Тома | Healthcheck |
|---|---|---|---|---|
| `postgres` | `postgres:17-alpine` | — | `pgdata` | `pg_isready` каждые 5 с |
| `redis` | `redis:7-alpine`, `--maxmemory 64mb --maxmemory-policy allkeys-lru` | — | — | — |
| `data` | `data/Dockerfile` (Go + ffmpeg + aria2) | `expose 8100` | `media`, `${NNIR_STREAMS_DIR:-streams}` | `wget /internal/health` с токеном |
| `api` | `backend/Dockerfile` (Python) | `expose 8000` | — | `urllib /api/health` |
| `web` | корневой `Dockerfile` (Angular → Node) | `expose 4000` | — | `wget :4000/` |
| `nginx` | `nginx:alpine` | `8080:80` | `nginx.conf`, `nnir_proxy.conf` (ro) | `wget :80/` |

Все с `restart: unless-stopped`. `api` зависит от `data` и `redis`; `web` — от
`api`; nginx — от `web`, `api`, `data`.

### Dockerfile-ы

**`Dockerfile` (web).** Две стадии: `node:22-alpine` собирает `npm ci` +
`npm run build`; рантайм-стадия копирует `dist/site` и запускает
`node dist/site/server/server.mjs`. Зависимости в рантайме не нужны — esbuild
кладёт express и Angular в `server.mjs`.

**`backend/Dockerfile` (api).** `python:3.12-slim`, `pip install -r
requirements.txt`, `COPY backend/*.py ./`, `uvicorn app:app`. Ни ffmpeg, ни
диска — образ маленький и переносимый.

**`data/Dockerfile`.** `golang:1.27-alpine` собирает `nnir-data` и
`nnir-migrate` (`CGO_ENABLED=0`, `-trimpath -ldflags "-s -w"`), рантайм —
`alpine:3.22` + `ffmpeg aria2 ca-certificates tzdata`. `CMD` (не `ENTRYPOINT`),
чтобы `docker compose run --rm data nnir-migrate …` подменял команду.

### Особые `extra_hosts`

В compose прописаны IP для `image.tmdb.org`, `api.themoviedb.org`,
`shikimori.one`, потому что локальный DNS стенда режет эти домены. На обычной
сети строки можно убрать — они ничего не ломают, но и не нужны.

## 3. Переменные окружения

### Общие

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `TZ` | `Europe/Moscow` | время расписаний и логов |
| `NNIR_DATA_TOKEN` | `nnir-dev-token` | общий секрет api ↔ data; **сменить** |
| `NNIR_ADMIN_EMAIL` | — | кому выдать админа при регистрации |
| `NNIR_COOKIE` | `nnir_token` | имя cookie сессии |
| `NNIR_STREAMS_DIR` | том `streams` | куда складывать скачанное (bind-путь) |

### PostgreSQL

| Переменная | По умолчанию |
|---|---|
| `NNIR_PG_USER` | `nnir` |
| `NNIR_PG_PASSWORD` | `nnir` |
| `NNIR_PG_DB` | `nnir` (логически `nnir_core`) |
| `NNIR_PG_MEDIA_DB` | `nnir_media` |

### data

`NNIR_MEDIA_DB_URL`, `NNIR_DATABASE_URL` (только переходный режим),
`NNIR_BRAIN_URL`, `NNIR_DATA_TOKEN`, `NNIR_ADMIN_EMAIL`, `NNIR_HLS`,
`NNIR_JOB_WORKERS`, `NNIR_LOG_LEVEL`, `NNIR_MEDIA_DIR`, `NNIR_STREAMS`,
`NNIR_TORRENT`, `NNIR_ARIA2_*`, `NNIR_STALL_SECONDS` — полный список в
[03-data-service.md](03-data-service.md#3-конфигурация).

### api

`NNIR_DATA_URL`, `NNIR_CORE_DB_URL`, `REDIS_URL`, `NNIR_TMDB_TOKEN` /
`NNIR_TMDB_KEY`, `NNIR_KP_KEY`, `NNIR_OMDB_KEY`, `NNIR_DISCOVER*`,
`NNIR_STATS*` — полный список в [02-backend.md](02-backend.md#2-конфигурация).
Ключи лежат в `secrets.env` вне репозитория (`it/.env` — симлинк на него) и
подключаются `env_file`.

### web

| Переменная | Значение | Зачем |
|---|---|---|
| `NNIR_API_BASE` | `http://nginx` | SSR видит ту же маршрутизацию, что браузер |
| `PORT` | `4000` | порт Node |
| `NODE_ENV` | `production` | |

## 4. nginx

`nginx.conf` монтируется как `/etc/nginx/conf.d/default.conf`. Основное:

- **gzip** уровня 6 для HTML/CSS/JS/JSON/SVG/woff2 (страница 89 КБ → 22,8 КБ);
- **кеш** `expires 7d` для `/posters/` и `/media/`; статика фронта кешируется
  express (`max-age 1y`);
- **`proxy_buffering off`** и таймауты 3600 с на `/api/stream/` — Range и HLS
  уходят сразу;
- **`client_max_body_size 64m`** для загрузок;
- **`/internal/` → 404**;
- **апстримы переменными** + `resolver 127.0.0.11`: Docker меняет IP при
  пересоздании контейнера, а блок `upstream` запоминал адрес на старте. Симптом
  без этого: после `docker compose up -d api` главная работает, страница тайтла
  отдаёт 502, пока не перезапустишь nginx;
- **`Host $http_host`**, а не `$host`: Angular SSR строит абсолютный адрес из
  `Host`; без порта запрос уходит в 80-й порт и страницы приезжают пустыми.

Маршрутная таблица — в [01-architecture.md](01-architecture.md#4-маршрутизация-nginx).

**После правки `nginx.conf` нужен reload:** nginx читает смонтированный файл
только при старте.

```bash
docker exec nnir-nginx nginx -t
docker exec nnir-nginx nginx -s reload
```

`docker compose up -d` конфиг не перечитывает — на этом легко потерять полчаса,
решив, что маршрут не работает.

## 5. Разнесённый стенд (`deploy/`)

Две машины: `storage` (postgres + data, диск) и `edge` (redis, api, web,
nginx). Порядок:

1. **Секреты.** `cp deploy/.env.example deploy/.env`, заполнить
   `NNIR_DATA_TOKEN` и пароль БД — одинаковые на обоих хостах.
2. **Образы.** Собрать на машине с тулчейном и перевезти:
   ```bash
   docker compose build data api web
   ./deploy/scripts/export-images.sh user@storage
   ./deploy/scripts/export-images.sh user@edge
   ```
3. **Данные.** `sudo mkdir -p /srv/nnir/{streams,media,pgdata}`;
   `./deploy/scripts/move-data.sh user@storage --apply`; базу — дампом
   `pg_dump -Fc | ssh … pg_restore`.
4. **Storage.** `cd deploy/storage && docker compose --env-file ../.env up -d`;
   проверить `curl -H "X-Data-Token: $NNIR_DATA_TOKEN" http://storage:8100/internal/health`.
5. **Edge.** В `deploy/.env`: `DATA_UPSTREAM=storage:8100`,
   `NNIR_DATA_URL=http://storage:8100`; `cd deploy/edge && docker compose
   --env-file ../.env up -d`. Сайт на `http://edge:8080`.

Особенности:

- в storage данные лежат bind-монтированиями (`/srv/nnir/*`) — бэкап и переезд
  обычным `rsync`;
- в edge nginx собран из шаблона `deploy/nginx/default.conf.template`;
  `NGINX_ENVSUBST_FILTER` подставляет только `*_UPSTREAM`, чтобы envsubst не съел
  `$http_host`, `$uri`;
- стриминг идёт через nginx на edge, поэтому для браузера всё остаётся
  same-origin: cookie, относительные HLS-сегменты и `?token=` работают как
  раньше;
- firewall: на storage открыть 8100 только для edge, 5432 наружу не публиковать.

Откат: `down` оба стека, затем `docker compose up -d` в корне — данные лежат в
тех же каталогах.

План «до прода», выбор инструментов и чего избегать — `deploy/PROD.md`.
Оценка памяти: storage ~50 МБ (postgres + data), edge ~100 МБ (api 62 + web 30 +
redis 10).

## 6. Автозапуск и расписание

`deploy/systemd/`:

| Юнит | Что делает |
|---|---|
| `nnir.service` | `docker compose -f $COMPOSE_FILE up -d --no-build` при загрузке, `down` при остановке; `EnvironmentFile=-/etc/nnir.env` |
| `nnir-backup.service` | разовый запуск `deploy/scripts/backup.sh /srv/nnir/backups` |
| `nnir-backup.timer` | ежедневно 04:30 + случайная задержка 15 мин, `Persistent=true` |

Установка:

```bash
sudo cp deploy/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nnir.service nnir-backup.timer
```

`/etc/nnir.env` — путь к compose-файлу (`COMPOSE_FILE=docker-compose.yml` или
`deploy/edge/docker-compose.yml`) и общие переменные.

## 7. Makefile

```bash
make help
make build           # образы data/api/web
make up              # весь стенд
make down / restart / ps / logs
make migrate         # старая SQLite → Postgres
make backup          # дамп + артефакты в ./backups
make restore F=...   # восстановление
make test            # go test ./... + ng build
make release TAG=v1.2.0   # test + tag + push (образы соберёт CI)
```

`make release` требует чистого состояния и тега вида `v1.2.0`.

## 8. TLS

Сейчас стенд работает по HTTP. Два варианта, оба не требуют правок приложения:

1. **Caddy** вместо портала nginx: один бинарь, конфиг в 5 строк, сам получает
   сертификаты. Для слабого хоста дешевле.
2. **nginx + certbot**: `listen 443 ssl http2`, сертификаты в томе, автопродление
   таймером.

После TLS включить `Secure` у cookie (`_set_cookie` в `app.py` и `data`), а
`allowedHosts` в `site/angular.json` сузить до реальных доменов.

## 9. Бэкапы

`deploy/scripts/backup.sh`:

- `pg_dump -Fc` базы `nnir` через `docker exec`;
- `tar.gz` тома `it_media` (постеры, кадры, HLS);
- `streams` **не** бэкапится: фильмы перекачиваются, а места занимают больше
  всего;
- ротация `RETENTION_DAYS` (по умолчанию 7).

```bash
make backup
RETENTION_DAYS=14 ./deploy/scripts/backup.sh /srv/backups
```

Восстановление:

```bash
cat backups/nnir-2026-12-02_0430.dump | \
  docker exec -i nnir-postgres pg_restore -U nnir -d nnir --clean --if-exists

# артефакты
docker run --rm -i -v it_media:/dst alpine sh -c 'cd /dst && tar -xzf -' \
  < backups/nnir-media-2026-12-02_0430.tar.gz
```

Вторую базу (`nnir_media`) дампить отдельно:

```bash
docker exec nnir-postgres pg_dump -U nnir -Fc nnir_media > backups/nnir-media-db.dump
```

Раз в месяц проверять восстановление на пустом стенде — иначе бэкап это ритуал,
а не гарантия.

## 10. CI и релиз

`.github/workflows/images.yml`:

- триггеры: тег `v*`, ручной `workflow_dispatch` (с `push` boolean);
- job `test`: `go vet ./... && go test ./...` в `data`, `npm ci && npx ng build`
  в `site`;
- job `build`: матрица `data | api | web`, `docker/build-push-action`,
  теги `semver`, `major.minor`, `latest` (только на тег), `sha`;
- registry — `ghcr.io/<owner>/nnir-{data,api,web}`;
- push — только на тег `v*` или при `inputs.push`.

Релиз:

```bash
make release TAG=v1.2.0
# на хосте:
docker compose pull && docker compose up -d --no-build
```

На слабом хосте ничего не собирается — только `pull` готовых образов.

## 11. Чек-лист «прод»

Из `deploy/PROD.md`, кратко:

1. Образы версионированы и собраны в CI, а не локальный `latest`.
2. Данные (`pgdata`, `media`) — вне контейнеров, bind-монтирования.
3. Бэкап по расписанию + проверенное восстановление.
4. Healthcheck, рестарт, алерт при падении (Uptime Kuma на `/api/health`).
5. Конфиг только через env, секреты не в git.
6. TLS на краю.
7. Логи: `docker compose logs` + logrotate (или Loki, когда нужен поиск).

Чего не брать: Terraform, Ansible, Vault, Kubernetes для двух домашних машин —
дороже, чем польза (аргументы в `deploy/PROD.md`).
