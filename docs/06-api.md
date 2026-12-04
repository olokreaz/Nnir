# 06. HTTP API

Полный контракт системы. Всё, что видит браузер, идёт через nginx на
относительные пути; внутренние вызовы «мозг ↔ data» — на `/internal/*` с общим
секретом.

- Base URL стенда: `http://localhost:8080`
- Формат: JSON (`application/json; charset=utf-8`), поля — camelCase.
- Ошибки: `{"detail": "текст"}`; коды 400/401/403/404/409/413/422/502/503.
- Авторизация: HttpOnly-cookie `nnir_token` **или** `Authorization: Bearer
  <token>`. Для медиа дополнительно `?token=<token>`.
- Админка: чужим **404** (не 401/403) — панель не подтверждает существование.

## 1. Каталог и поиск (api)

### GET /api/titles

Весь каталог из снимка в памяти.

```json
[
  {
    "id": "kuhnya",
    "title": "Кухня",
    "year": 2012,
    "genre": "комедия",
    "rating": 7.4,
    "category": "rus",
    "description": "...",
    "poster": "/posters/...",
    "duration": null,
    "seasons": 6,
    "likes": 3,
    "addedAt": "2026-11-25T04:18:00Z",
    "cast": ["..."],
    "tags": ["..."],
    "awards": [],
    "stills": ["/media/..."],
    "aiSummary": "...",
    "featured": false
  }
]
```

### GET /api/genres

```json
[{"genre": "комедия", "count": 42}, {"genre": "драма", "count": 31}]
```

### GET /api/genres/{genre}

Параметры: `sort=popular|rating|year|title` (по умолчанию `popular`),
`limit=1..1000` (500).

```json
{"genre": "комедия", "total": 42, "sort": "popular", "items": [ ... ]}
```

### GET /api/search?q=

Поиск по каталогу + внешним карточкам. При промахе — OMDB/Shikimori. Пустой
`q` возвращает весь каталог.

```bash
curl -s 'localhost:8080/api/search?q=кухня'
curl -s 'localhost:8080/api/search?q=interny'      # транслит
curl -s 'localhost:8080/api/search?q=тажки'        # опечатка → «Во все тяжкие»
```

### GET /api/titles/{id}

Карточка каталога или внешнего тайтла (404, если нет). Побочный эффект:
запускает прогрев похожих.

### GET /api/titles/{id}/similar

До 8 похожих: свои по категории/тегам, затем внешние из кеша.

### POST /api/omdb/refresh

Админ. Запускает обогащение в фоне: `{"started": true, "note": "..."}`.

## 2. Торренты и заказы (api)

### GET /api/torrents

| Параметр | Значение |
|---|---|
| `q` | поисковый запрос (если нет — берётся из `title_id`) |
| `title_id` | id тайтла: имя, аниме-название, IMDb id |
| `season` | 1..99 — жёсткий фильтр по сезону |
| `part` | 1..9 — часть сезона |

Ответ — массив:

```json
[{
  "tracker": "rutor", "trackerName": "Rutor",
  "title": "Кухня / S01 / ...",
  "size": "1.4 GB", "sizeBytes": 1500000000,
  "seeds": 120, "peers": 8, "date": "...",
  "magnet": "magnet:?xt=urn:btih:...", "url": "...",
  "seasonLabel": "S01", "seasonMatch": true,
  "part": 1, "partLabel": "P1", "partMatch": true,
  "voice": ["Дубляж"], "voiceLabel": "Дубляж",
  "year": 2012, "yearMatch": true
}]
```

Кеш 20 минут (`nnir:torrents:*`).

### POST /api/torrents/peek

```json
{"magnet": "magnet:?xt=urn:btih:..."}
```

Ответ: `{"cached": false, "name": "...", "size": 123, "files": [...]}`. Кеш
сутки.

### POST /api/orders

Требует сессию.

```json
{"titleId": "kuhnya", "episode": 1, "magnet": "необязательно"}
```

Ответ:

```json
{
  "order": { "...": "заказ" },
  "started": true,
  "awaiting": false
}
```

`awaiting=true` — заказ ждёт одобрения админа (раздача ≥ 50 ГБ или явный
`pending`). Ошибки: 404 «Тайтл не найден», 404 «Нет раздач на трекерах».

### GET /api/orders

Список заказов пользователя; состояние подмешивается из data.

### DELETE /api/orders/{id}

Отмена только для `pending_approval`, `rejected`, `error`; иначе 403. Строка
удаляется из core, задача помечается `cancelled`.

### POST /api/admin/orders/{id}/approve

Админ. Тело: `{"magnet": "необязательно"}`. Ставит `queued`.

### POST /api/admin/orders/{id}/reject

Админ. Ставит `rejected`.

### POST /api/admin/orders/manual

Админ. Тело:

```json
{"titleId": "kuhnya", "magnet": "magnet:?xt=urn:btih:...", "name": "Раздача", "start": true}
```

### POST /api/admin/orders/torrent?title_id=&name=&start=1

Админ. Тело — сам `.torrent` (до 4 МБ). Сервер считает infohash, собирает
magnet и создаёт заказ.

### POST /api/discover/run?limit=

Админ. Запускает наполнение в фоне. `limit` 0..500 (0 = `NNIR_DISCOVER_MAX`).

### GET /api/discover/status

Админ. Последние прогоны, статистика `discover_seen`, доступность data.

### GET /api/health

```json
{"status": "ok", "service": "nnir-brain", "time": "...", "data": true, "redis": "configured"}
```

Всегда 200 — используется healthcheck-ом и мониторингом.

## 3. Пользовательские данные (api)

Все ручки требуют сессию; `banned` → 403.

| Метод и путь | Тело / параметры | Ответ |
|---|---|---|
| `GET /api/favorites` | — | `{"ids": ["kuhnya", ...]}` |
| `POST /api/titles/{id}/like` | — | `{"liked": true, "likes": 5}` |
| `GET /api/comments?title=` | — | массив комментариев |
| `POST /api/comments?title_id=` | `{"text": "..."}` | созданный комментарий |
| `GET /api/watch` | — | до 8 позиций прогресса |
| `POST /api/watch` | `{"titleId","progress","episode","position","duration"}` | `{"ok": true}` |
| `GET /api/activity` | — | до 50 событий |
| `POST /api/activity` | `{"type","titleId","detail"}` | `{"ok": true}` |

`type` события: `watch | order | favorite | magnet`. `progress` 0..100.

## 4. Авторизация (api)

### POST /api/auth/register

```json
{"name": "Имя", "email": "a@b.c", "password": "secret1"}
```

Возвращает `{"code": "123456"}`. Код живёт 10 минут. Почта не отправляется:
проект учебный, код показывается сразу. Валидация: имя 1–60, email, пароль 6–128,
email уникален (409).

### POST /api/auth/verify

```json
{"code": "123456"}
```

Создаёт пользователя и сессию, ставит cookie. Ответ:

```json
{"user": {"id","name","email","avatarColor","isAdmin"}, "token": "tok-..."}
```

Первый зарегистрированный (или `NNIR_ADMIN_EMAIL`) получает `isAdmin`.

### POST /api/auth/login

```json
{"email": "a@b.c", "password": "secret1"}
```

404 — нет аккаунта, 401 — неверный пароль, 403 — бан. Ответ как у `verify`.

### POST /api/auth/logout

Удаляет сессию и cookie → `{"ok": true}`.

### GET /api/auth/me

Текущий пользователь или 401.

### Cookie

```
Set-Cookie: nnir_token=tok-...; HttpOnly; Path=/; SameSite=Lax
```

`Secure` не ставится, пока стенд без TLS (план — см. 07-deployment).

## 5. Админка (api)

| Метод и путь | Назначение |
|---|---|
| `GET /api/admin/stats` | счётчики core + объём/очередь из data |
| `GET /api/admin/orders` | все заказы с владельцами |
| `DELETE /api/admin/orders/{id}` | удалить заказ и файлы |
| `GET /api/admin/users?q=&admins=1&ordered=1` | список/поиск пользователей |
| `PATCH /api/admin/users/{id}` | `{"isAdmin": bool, "banned": bool}`; свой аккаунт — 409 |
| `GET /api/admin/stats/history?range=24h\|7d\|30d` | ряд точек |
| `POST /api/admin/stats/snapshot` | снять срез сейчас |
| `GET /api/admin/stats/export?range=7d&format=json\|markdown` | выгрузка для модели |
| `POST /api/admin/cache/purge` | сброс `nnir:torrents:*` и `nnir:search:*` |

`GET /api/admin/stats`:

```json
{
  "users": 12, "admins": 1, "banned": 0, "titles": 255, "orders": 30,
  "active": 2, "pending": 1, "ready": 25, "errors": 2, "rejected": 0,
  "mainBytes": 123456789, "filesBytes": 987654321,
  "bytes": 5000000000, "jobsQueued": 0, "jobsRunning": 1, "jobsErrors": 0
}
```

`export` в markdown отдаёт таблицы, готовые для вставки в чат модели; в JSON —
тот же набор (текущие значения, изменения за период, активность за сутки, ряд).

## 6. Данные и стриминг (data)

Публичные ручки `data` (за nginx): `/api/stream/*`, `/posters/*`, `/media/*`,
`POST /api/admin/orders/{id}/webcopy`, `POST /api/admin/upload`.

### GET /api/stream/{orderId}

Параметры: `episode` (номер серии), `token` (если нет cookie/Bearer).

Условия: заказ существует, принадлежит пользователю, `status=ready`, файл на
диске. Иначе 404/409.

Заголовки: `Content-Type` по расширению, `Cache-Control: private, max-age=0`,
`Accept-Ranges: bytes` (ставит `ServeContent`). Поддерживаются `Range`,
`If-Range`, `HEAD`; ответ `206` с `Content-Range`.

```bash
TOKEN=...
curl -s -D- -o /dev/null -H "Authorization: Bearer $TOKEN" \
  'localhost:8080/api/stream/d-abc?episode=1'
curl -s -D- -o /dev/null -H "Range: bytes=0-4095" \
  "localhost:8080/api/stream/d-abc?episode=1&token=$TOKEN"
```

Если рядом есть `*.web.mp4` (> 1 МБ), отдаётся она.

### GET /api/stream/{id}/preview

Общий постер заказа (`preview.jpg`), `image/jpeg`, `private, no-store`.

### GET /api/stream/{id}/episode-preview?episode=N

Кадр серии; генерируется ffmpeg-ом лениво.

### GET /api/stream/{id}/chapters и /chapters.vtt

Главы из контейнера: JSON (`[{title,start,end}]`) и WebVTT для
`<track kind="chapters">`.

### GET /api/stream/{id}/hls/{ep}/{file}

`master.m3u8`, `index.m3u8`, `segNNN.ts`, ключи, папки вариантов озвучек.
Плейлисты переписываются: `?token=` добавляется в сегменты, `EXT-X-KEY` и
`EXT-X-MEDIA`.

### POST /api/admin/orders/{id}/webcopy

Админ. Пересобрать браузерную копию (AAC) для заказа.

### POST /api/admin/upload

Админ. `multipart/form-data` или сырое тело: видео/zip до 64 МБ (nginx).
Параметр `?title=` — подсказка названия. Создаёт заказ и ставит работы.

### GET /posters/{name}, GET /media/{path}

Артефакты; nginx ставит `expires 7d`. Пути валидируются.

## 7. Внутренний API data (`/internal/*`)

Закрыт `X-Data-Token` (или `?token=`). Наружу nginx отдаёт `/internal/` как 404.

| Метод и путь | Тело | Ответ |
|---|---|---|
| `POST /internal/orders` | заказ (`id, userId, titleId, title, episode, source, magnet, status, torrentSize, alternatives`) | DTO заказа |
| `PATCH /internal/orders/{id}` | `{"status","progress","magnet","files","mediaInfo",...}` | DTO заказа |
| `DELETE /internal/tasks/{id}` | — | `{"deleted": true}` |
| `GET /internal/tasks?ids=d-1,d-2` | — | `[{id,status,progress,filePath,fileSize,preview,error,mediaInfo,files}]` |
| `POST /internal/jobs` | `{"kind":"preview\|webcopy\|hls","orderId","file","episode"}` | `{"queued": true}` |
| `POST /internal/assets/fetch` | `{"url","kind","owner","key"}` | `{"url":"/media/...","bytes","sha256","reused"}` |
| `GET /internal/peek?magnet=` | — | сам объект `{name,size,files}` или 404 |
| `PUT /internal/peek` | `{"magnet","peek"}` | `{"ok": true}` |
| `POST /internal/torrent/peek` | `{"magnet","timeout"}` | `{"name","size","files":[...]}` |
| `GET /internal/stats` | — | `{"bytes","jobsQueued","jobsRunning","jobsErrors",...}` |
| `GET /internal/health` | — | `{"status":"ok"}` |

### GET /internal/session (api ← data)

```
Authorization: Bearer <token>
X-Data-Token: <secret>
```

Ответ — DTO пользователя. 401/403 — сессии нет; 503 — `NNIR_DATA_TOKEN` не
задан.

## 8. Соглашения и жизненный цикл

- Идентификаторы заказов — `d-<hex>`; они же `download_tasks.id`.
- Заказ: `pending_approval → queued → downloading → ready`; ветки `error`,
  `rejected`, `cancelled`. `remuxing` объявлен в схеме, но воркером не
  выставляется (remux идёт внутри finalize).
- Работа: `queued → running → done | error`.
- `mediaInfo` в заказе: `{hls: "/api/stream/.../master.m3u8", audio: [...],
  webcopy: "done", episodes: {"1": {audio: [...]}}}`.
- Все времена — ISO-8601 с `Z`.
- Пустой ответ data при недоступности → 502 `{"detail": "..."}` от «мозга».

## 9. Быстрый smoke-тест

```bash
BASE=http://localhost:8080

curl -s $BASE/api/health
curl -s $BASE/api/titles | jq 'length'
curl -s "$BASE/api/search?q=кухня" | jq '.[0].title'
curl -s "$BASE/api/torrents?title_id=kuhnya" | jq '.[0] | {tracker,seeds}'

# регистрация (код в ответе)
curl -s -X POST $BASE/api/auth/register -H 'content-type: application/json' \
  -d '{"name":"Тест","email":"test@example.com","password":"secret1"}'
curl -s -X POST $BASE/api/auth/verify -H 'content-type: application/json' \
  -d '{"code":"123456"}' -c /tmp/nnir.cookies

curl -s -b /tmp/nnir.cookies $BASE/api/auth/me
curl -s -b /tmp/nnir.cookies $BASE/api/orders
```

Полный список ручек «мозга» — `grep -nE '@app\.(get|post|patch|delete)' backend/app.py`,
маршруты data — `data/internal/api/api.go: Handler()`.
