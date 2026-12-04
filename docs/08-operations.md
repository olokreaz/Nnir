# 08. Эксплуатация и диагностика

Практический runbook: как проверить, что всё живо, что делать, когда что-то
сломалось, как обслуживать очереди и кеши. Все команды — из корня `it/`.

## 1. Ежедневные проверки

```bash
docker compose ps                      # все Up/healthy
curl -s localhost:8080/api/health      # {"status":"ok","data":true,...}
docker stats --no-stream               # память/CPU по контейнерам
df -h                                  # место под streams и media
```

Ожидаемое состояние:

| Сервис | Признак здоровья |
|---|---|
| postgres | `healthy`, `pg_isready` |
| data | `healthy`, `/internal/health` с токеном отвечает |
| api | `healthy`, `/api/health` 200, `data: true` |
| web | `healthy`, `GET /` отдаёт HTML с карточками |
| nginx | `healthy`, `:8080` отвечает |
| redis | без healthcheck, проверять `redis-cli ping` при необходимости |

## 2. Логи

```bash
docker compose logs -f --tail=100          # всё
docker compose logs -f api                 # «мозг»
docker compose logs -f data                # загрузка, ffmpeg, стриминг
docker exec nnir-nginx tail -f /var/log/nginx/access.log
```

`data` пишет JSON (`slog`): `{"level":"INFO","msg":"заказ готов","order":...}`.
`api` — обычный текст uvicorn + префиксы `nnir.core`, `nnir.catalog`.

Полезные фильтры:

```bash
docker compose logs data | grep -i 'job failed'
docker compose logs api  | grep -i 'наполнение'
docker compose logs data | grep 'order=' | tail -50
```

## 3. Типовые сбои

### 3.1 Страница 200, но пустая (нет карточек)

Причина почти всегда — `Host` без порта: nginx передал `$host`, Angular SSR
построил `http://<ip>/api/...` (порт 80) и получил ECONNREFUSED. Проверка:

```bash
docker exec nnir-nginx grep -n 'proxy_set_header Host' /etc/nginx/conf.d/default.conf
# должно быть $http_host во всех location с /api
curl -s localhost:8080/title/kuhnya | grep -c 'title-card'
```

Лечение: `$http_host` в `nginx.conf`, затем `nginx -s reload`.

### 3.2 502 на странице тайтла после обновления api

nginx запомнил старый IP контейнера. В конфиге апстримы заданы переменными с
`resolver 127.0.0.11 valid=10s` — если 502 держится дольше 10 секунд, проверьте,
что конфиг действительно с `resolver`, и перезагрузите nginx.

### 3.3 Изменения в `nginx.conf` не применяются

nginx читает смонтированный файл только при старте:

```bash
docker exec nnir-nginx nginx -t && docker exec nnir-nginx nginx -s reload
```

### 3.4 `/internal/*` отвечает 503 или 401

- 503 — `NNIR_DATA_TOKEN` пуст у data. Задать и перезапустить.
- 401 — токены не совпадают у api и data. Проверить `docker compose config` /
  `deploy/.env`.

```bash
docker exec nnir-data wget -qO- --header="X-Data-Token: $NNIR_DATA_TOKEN" \
  http://127.0.0.1:8100/internal/health
```

### 3.5 Стрим 401

`data` не смог проверить сессию:

- «мозг» недоступен (`NNIR_BRAIN_URL`), или
- токен не передан (нет cookie/Bearer/`?token=`), или
- сессия удалена (бан/выход).

Проверка:

```bash
docker exec nnir-data wget -qO- --header="X-Data-Token: $NNIR_DATA_TOKEN" \
  --header="Authorization: Bearer $TOKEN" http://api:8000/internal/session
```

Для HLS токен должен быть в каждом сегменте — это делает `rewritePlaylist`;
если сегменты 401, смотреть логи data и запрос плейлиста.

### 3.6 Заказ висит в `downloading`

- раздача без сидов: через `NNIR_STALL_SECONDS` (90 с) задача упадёт с понятной
  ошибкой;
- aria2 не запустился: в логах `aria2c не запустился`; проверить `aria2c --version`
  в контейнере и `NNIR_ARIA2_SPAWN`;
- data перезапустилась: `RequeueStale` вернёт задачу в очередь при следующем
  старте/цикле.

### 3.7 Заказ `ready`, но плеер 404 «Серия не найдена»

Файл мог быть удалён/переименован (remux mkv→mp4). `orderFilePath` пробует
альтернативный контейнер и первый живой файл; если не помогло — проверить папку:

```bash
docker exec nnir-data ls -la /srv/streams/<order_id>
```

### 3.8 HLS не появляется

- `NNIR_HLS=0` — выключено;
- очередь забита: смотреть `jobsQueued`/`jobsRunning` в `/api/admin/stats`;
- ffmpeg упал: `docker compose logs data | grep 'job failed'`;
- задача застряла в `running` после рестарта — вернуть в очередь:

```sql
UPDATE media_jobs
SET status='queued', started_at=NULL
WHERE status='running' AND started_at < now() - interval '2 hours';
```

### 3.9 Нет меню «Озвучка»

Оно появляется только у файлов, собранных в HLS с несколькими аудиогруппами.
Старые заказы нужно пересобрать: админ → `webcopy`, либо поставить `hls`-работу
вручную:

```bash
curl -s -X POST localhost:8080/api/admin/orders/<id>/webcopy \
  -H "Cookie: nnir_token=$TOKEN"
```

(В админке кнопка «Пересобрать» делает то же.)

### 3.10 Поиск ничего не находит

- каталог пуст: `curl -s localhost:8080/api/titles | jq length`;
- «мозг» не видит базу: в логах `каталог: первый снимок не удался`;
- внешние источники недоступны: проверить ключи в `secrets.env` (вне
  репозитория) и
  `docker compose logs api | grep -i omdb`;
- Redis мёртв — поиск работает, но без кеша (медленнее).

### 3.11 Ночное наполнение не сработало

```bash
curl -s -H "Cookie: nnir_token=$TOKEN" localhost:8080/api/discover/status | jq
docker compose logs api | grep -i 'наполнение'
```

Причины: `NNIR_DISCOVER=0`, не тот `TZ`, все источники вернули пусто,
`NNIR_DISCOVER_MAX=0`. Ручной запуск:

```bash
curl -s -X POST -H "Cookie: nnir_token=$TOKEN" \
  'localhost:8080/api/discover/run?limit=20'
```

### 3.12 «Мозг» отдаёт 503 на избранное/комментарии

`NNIR_CORE_DB_URL` не задан или база недоступна. Доменные ручки специально
отвечают 503, а не пустотой.

### 3.13 Диск заполнен

```bash
du -sh /srv/nnir/streams /srv/nnir/media /srv/nnir/pgdata
docker system df
```

Что делать:

- удалить ненужные заказы через админку (файлы удалит data);
- почистить `backups/` (ротация уже есть);
- перенести `NNIR_STREAMS_DIR` на большой диск и перезапустить data;
- `docker image prune -f` после обновлений.

### 3.14 Бан не разлогинил

`PATCH /api/admin/users/{id}` с `banned=true` удаляет сессии в той же
транзакции. Если пользователь остался — проверить, что запрос дошёл до «мозга»
(nginx маршрутизирует `/api/admin/users` на api), и посмотреть
`SELECT count(*) FROM sessions WHERE user_id=…`.

## 4. Обслуживание

### Кеши

```bash
# сброс кешей раздач и поиска (только админ)
curl -s -X POST -H "Cookie: nnir_token=$TOKEN" localhost:8080/api/admin/cache/purge
```

Redis можно чистить целиком (`docker exec nnir-redis redis-cli FLUSHALL`) —
кеши короткоживущие, потеря не критична.

### Очереди

```sql
-- что в очереди скачивания
SELECT id, status, progress, error FROM download_tasks ORDER BY created_at DESC LIMIT 20;
-- что в ffmpeg
SELECT kind, status, count(*) FROM media_jobs GROUP BY 1,2;
```

Вернуть застрявшие задачи:

```sql
UPDATE download_tasks SET status='queued', updated_at=now()
WHERE status IN ('downloading','remuxing') AND updated_at < now() - interval '1 hour';
```

### Статистика

- срез вручную: `POST /api/admin/stats/snapshot`;
- история: `GET /api/admin/stats/history?range=7d`;
- выгрузка для модели: `GET /api/admin/stats/export?format=markdown`;
- чистка старых срезов — автоматически (`NNIR_STATS_RETENTION_DAYS`).

### Обновление стенда

```bash
git pull
docker compose build data api web
docker compose up -d
docker exec nnir-nginx nginx -s reload   # если менялся конфиг
```

С образами из CI:

```bash
docker compose pull && docker compose up -d --no-build
```

## 5. Мониторинг

Минимум:

- Uptime Kuma (или аналог) пингует `/api/health` и главную, алерт в Telegram;
- healthcheck-и Docker уже перезапускают упавшие контейнеры;
- раз в сутки смотреть `docker compose ps` и свободное место.

Что стоит отслеживать, если появится Prometheus/Netdata:

| Метрика | Откуда |
|---|---|
| доступность data | `/internal/health` с токеном |
| длина очереди скачивания | `download_tasks` по статусам |
| очередь ffmpeg | `/internal/stats` (`jobsQueued/jobsRunning/jobsErrors`) |
| объём `streams`/`media` | `du` или `/internal/stats.bytes` |
| 5xx на api | логи nginx |
| ошибки обогащения | `titles.omdb_error` |

## 6. Безопасность

- Сменить `NNIR_DATA_TOKEN` и пароль Postgres при первом развёртывании.
- Ключи API — только в `secrets.env` вне репозитория, не в git и не в образе.
- `/internal/*` закрыт и на nginx (404), и токеном.
- Админка отвечает 404 чужим — не менять это на 403 без причины.
- Загрузки ограничены 64 МБ на nginx и проверяются на zip-slip.
- TLS пока нет: cookie без `Secure`; не выставлять стенд в интернет без TLS.
- После смены `NNIR_DATA_TOKEN` перезапустить `api` и `data` одновременно.

## 7. Аварийные сценарии

| Сценарий | Действия |
|---|---|
| упал Postgres | `docker compose up -d postgres`; проверить `pgdata`/место; при повреждении — восстановить дамп |
| потерян том `media` | постеры и кадры перекачаются при обогащении; HLS пересоберётся работами |
| потерян `streams` | заказы останутся `ready` со ссылками в пустоту; удалить заказы и поставить заново |
| «мозг» не стартует | `docker compose logs api`; чаще всего нет `NNIR_DATA_URL`/`NNIR_CORE_DB_URL` |
| nginx не стартует | `docker exec` не поможет; `docker compose logs nginx` — синтаксис конфига |
| всё сломалось | `docker compose down && docker compose up -d`; данные в томах сохраняются |

## 8. Полезные однострочники

```bash
# кто на каком порту
docker compose ps --format 'table {{.Name}}\t{{.Status}}\t{{.Ports}}'

# размер томов
docker system df -v | grep -E 'it_|nnir'

# последние 20 заказов с ошибками
docker exec nnir-postgres psql -U nnir -d nnir -c \
  "SELECT id, title, status, error FROM orders WHERE status='error' ORDER BY created_at DESC LIMIT 20;"

# состояние очереди media
docker exec nnir-postgres psql -U nnir -d nnir_media -c \
  "SELECT kind, status, count(*) FROM media_jobs GROUP BY 1,2 ORDER BY 1,2;"

# проверить, что рендер серверный
curl -s localhost:8080/ | grep -o 'title-card' | head -1
```
