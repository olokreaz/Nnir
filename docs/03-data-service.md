# 03. Сервис данных `data` (Go)

`data/` — единственный сервис, который владеет тяжёлыми данными: базой
`nnir_media`, каталогами с файлами, загрузкой торрентов (aria2), конвертацией
(ffmpeg) и стримингом. «Мозг» не читает его таблицы напрямую — только через
`/internal/*` с общим секретом.

Статусы заказа и работ — [diagrams/download-lifecycle.html](diagrams/download-lifecycle.html).

Запуск: `/usr/local/bin/nnir-data`, по умолчанию `:8100`. В контейнере рядом
живут `aria2c` и `ffmpeg` (образ `alpine:3.22` + `ffmpeg aria2 ca-certificates
tzdata`).

## 1. Устройство процесса

```
nnir-data
├── HTTP-сервер (:8100)
│   ├── публичные /api/...   — только то, что осталось у data
│   ├── /posters, /media     — артефакты
│   └── /internal/...        — для «мозга», X-Data-Token
├── torrent.Worker           — очередь скачивания (goroutine)
│   └── aria2c (JSON-RPC :6801, спавнится из процесса)
└── api.RunJobs(N)           — N воркеров media_jobs (goroutine)
    └── ffmpeg / ffprobe
```

Точки входа:

| Команда | Назначение |
|---|---|
| `cmd/nnir-data` | основной сервер: миграции, воркеры, стриминг |
| `cmd/nnir-migrate` | разовый перенос старой SQLite (`-sqlite`, `-posters`, `-media`) |

Обе собираются в одном Dockerfile; `CMD` (а не `ENTRYPOINT`) позволяет
`docker compose run --rm data nnir-migrate …` подменить команду целиком.

## 2. Пакеты

| Пакет | Ответственность |
|---|---|
| `internal/config` | чтение env, валидация («нужна хотя бы одна база»), абсолютные пути |
| `internal/api` | маршруты, middleware, стриминг, админ-файлы, очередь работ |
| `internal/db` | `Store` (core), `MediaStore` (media), `Tasks`, `Jobs`, `db.Migrate`, схемы |
| `internal/media` | `ffprobe`: кодеки/дорожки/главы; `ffmpeg`: превью, webcopy, HLS, remux |
| `internal/torrent` | aria2 RPC, спавн демона, воркер, `Peek`, разбор `.torrent`, номера серий |
| `internal/passwd` | pbkdf2-совместимость (нужна мигратору и переходному режиму) |

## 3. Конфигурация

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `NNIR_DATA_ADDR` | `:8100` | адрес HTTP |
| `NNIR_DATABASE_URL` | — | общая база (`nnir_core`); режим без зеркала |
| `NNIR_MEDIA_DB_URL` | — | своя база `nnir_media`; основной режим |
| `NNIR_BRAIN_URL` | — | адрес «мозга» для `/internal/session` |
| `NNIR_MEDIA_DIR` | `/srv/media` | артефакты: постеры, кадры, превью, HLS |
| `NNIR_STREAMS` | `/srv/streams` | скачанные файлы заказов |
| `NNIR_DATA_TOKEN` | — | общий секрет; пусто → `/internal/*` 503 |
| `NNIR_ADMIN_EMAIL` | — | кому выдать админа при регистрации (переходный режим) |
| `NNIR_HLS` | `1` | собирать HLS для несовместимых файлов и мультиозвучки |
| `NNIR_FFMPEG` / `NNIR_FFPROBE` | `ffmpeg` / `ffprobe` | бинари |
| `NNIR_JOB_WORKERS` | `2` | параллельных ffmpeg-задач |
| `NNIR_JOB_POLL_MS` | `700` | период опроса очереди |
| `NNIR_PUBLIC_BASE` | — | внешний адрес для абсолютных ссылок в HLS |
| `NNIR_TRUST_COOKIES` | `true` | читать cookie `nnir_token` |
| `NNIR_COOKIE` | `nnir_token` | имя cookie |
| `NNIR_SESSION_TTL_H` | `0` | TTL сессии, 0 = бессрочно (переходный режим) |
| `NNIR_LOG_LEVEL` | `info` | `debug/info/warn/error` |
| `NNIR_TORRENT` | `true` | включить торрент-движок |
| `NNIR_ARIA2_RPC` | `http://127.0.0.1:6801/jsonrpc` | RPC aria2 |
| `NNIR_ARIA2_SECRET` | `nnir` | секрет RPC |
| `NNIR_ARIA2_SPAWN` | `true` | запускать aria2c из процесса |
| `NNIR_ARIA2_BIN` | `aria2c` | бинарь |
| `NNIR_STALL_SECONDS` | `90` | сколько ждать прогресса, прежде чем признать раздачу мёртвой |

Валидация: `Load()` падает, если не задана ни одна база; пути приводятся к
абсолютным.

## 4. HTTP-маршруты

Роутер — стандартный `http.ServeMux` Go 1.22+ (`"GET /api/..."`), поэтому
методы и path-value разбираются без сторонних библиотек.

### Публичные (то, что осталось у data)

| Метод и путь | Назначение |
|---|---|
| `GET /api/stream/{id}` | видео серии: Range/206, webcopy, проверка владельца |
| `GET /api/stream/{id}/preview` | общий постер заказа |
| `GET /api/stream/{id}/episode-preview?episode=` | кадр серии (лениво ffmpeg) |
| `GET /api/stream/{id}/chapters` | главы JSON |
| `GET /api/stream/{id}/chapters.vtt` | главы WebVTT (`kind="chapters"`) |
| `GET /api/stream/{id}/hls/{ep}/{file…}` | HLS: плейлисты, сегменты, ключи |
| `POST /api/admin/orders/{id}/webcopy` | админ: пересобрать браузерную копию |
| `POST /api/admin/upload` | админ: загрузить архив/видео и создать заказ |
| `GET /posters/{name}` | постеры и кадры (кеш 7 дней на nginx) |
| `GET /media/{path…}` | прочие артефакты |

Пользовательские ручки (авторизация, избранное, заказы, админ-сводка) с data
сняты и отвечают 404 — их обслуживает «мозг».

### Внутренние (`X-Data-Token`)

| Метод и путь | Назначение |
|---|---|
| `POST /internal/orders` | создать задачу по заказу |
| `PATCH /internal/orders/{id}` | статус, прогресс, magnet, файлы, mediaInfo |
| `DELETE /internal/tasks/{id}` | удалить задачу и файлы |
| `GET /internal/tasks?ids=d-1,d-2` | состояние задач для слияния в UI |
| `POST /internal/jobs` | поставить работу (`preview`/`webcopy`/`hls`) |
| `POST /internal/assets/fetch` | скачать постер/кадр, sha256-дедуп, вернуть путь |
| `GET /internal/peek`, `PUT /internal/peek` | кеш «заглянуть в раздачу» (сутки) |
| `POST /internal/torrent/peek` | метаданные magnet через aria2 |
| `GET /internal/stats` | объём папок, очередь работ, счётчики |
| `GET /internal/health` | readiness для compose/мониторинга |

Проверка секрета: `X-Data-Token`, допускается `?token=` (для healthcheck).
Пустой `NNIR_DATA_TOKEN` → 503; неверный → 401.

## 5. Авторизация

`data` больше не имеет таблицы `sessions`. Токен берётся из:

1. `Authorization: Bearer <token>`;
2. cookie `nnir_token` (если `NNIR_TRUST_COOKIES`);
3. `?token=` — только для стриминга (`streamToken`), потому что `<video>` и
   hls.js не умеют добавлять заголовки.

Проверка:

```
GET {NNIR_BRAIN_URL}/internal/session
    Authorization: Bearer <token>
    X-Data-Token: <secret>
```

Успех — DTO пользователя (`id`, `name`, `email`, `avatarColor`, `isAdmin`,
`banned`). 401/403 «мозга» → 401 клиенту. Если «мозг» недоступен и задан
`NNIR_DATABASE_URL`, используется запасная таблица `sessions` в core.

Особенности:

- `requireAdmin` отвечает **404**, а не 403: админские маршруты не должны
  подтверждать своё существование.
- `banned` → 403 на стримах и заказах.
- Стрим отдаётся только владельцу задачи (`o.UserID != u.ID` → 404) и только
  при `status = ready`.

## 6. Стриминг

### 6.1 Выбор файла

`orderFilePath(o, episode)`:

1. Если в `files` есть серия с номером `episode` — берётся её путь.
2. Иначе — первый файл списка.
3. `o.FilePath` — только запасной вариант.
4. Если файл исчез (remux mkv→mp4 удалил оригинал), пробуются то же имя с
   другим контейнером (`.mp4` ↔ `.mkv`) и первый живой файл заказа.
5. Путь проверяется `insideStreams` — выход за `/srv/streams` запрещён.

Раньше для серии 1 всегда брался `o.FilePath`, а воркер кладёт туда remux одной
из серий: плеер открывал «E01», а играла шестая. Теперь номер серии решает.

### 6.2 Прогрессивная отдача

`http.ServeContent` сам разбирает `Range`, `If-Range`, `HEAD` и отдаёт `206` /
`416`; файл не читается в память. `Content-Type` — по расширению (`mp4`,
`webm`, `mkv`, `ts`), `Cache-Control: private, max-age=0`.

Если рядом лежит браузерная копия `*.web.mp4` размером > 1 МБ, отдаётся она:
оригинал с AC-3/DTS браузер не декодирует.

### 6.3 HLS

`GET /api/stream/{id}/hls/{ep}/{file}` отдаёт только известные имена
(`hlsRelPath`): `master.m3u8`, `index.m3u8`, `segNNN.ts`, `key`, `audio`-варианты
— одна папка варианта, без `..` и абсолютных путей.

Плейлисты переписываются на лету (`rewritePlaylist`): в ссылки сегментов,
`EXT-X-KEY` и `EXT-X-MEDIA` добавляется тот же `?token=`, что пришёл в запросе.
Без этого hls.js получил бы 401 на каждый сегмент (он ходит отдельными GET-ами
без заголовков). В режиме cookie переписывать не нужно, но код не различает
режимы — токен просто дублируется.

Мультиозвучка: `EnsureHLS` собирает `master.m3u8` с `EXT-X-MEDIA` на каждую
аудиодорожку и отдельными `hls/<ep>/<n>/index.m3u8`. Видео копируется, если
кодек браузерный (без перекодирования всего фильма). Плеер показывает меню
«Озвучка» и переключает `hls.audioTrack`.

### 6.4 Главы

`ffprobe -show_chapters` → `[]Chapter` (нормализованные концы: у последней главы
конец = длительность файла) → JSON и WebVTT. На таймлайне VidStack это секции,
как на YouTube. Нулевая длина главы не создаёт реплику нулевой длины.

### 6.5 Превью

- `EnsurePreview`: кадр `<name>.nnir-preview.jpg`, переиспользуется, если
  mtime свежее исходника.
- `EnsureOrderPreview`: общий `preview.jpg` в папке заказа по первому файлу.
- `episode-preview` генерирует кадр лениво, если его ещё нет.
- Отдаются с `Cache-Control: private, no-store`: привязка «файл → кадр» может
  измениться, а `304` навсегда оставил бы чужую картинку.

## 7. Скачивание

### 7.1 Очередь

`tasks` — либо `db.Tasks` (база `nnir_media`), либо `db.Store` (режим без
зеркала). Минимум для воркера:

```go
RequeueStale(ctx)      // вернуть застрявшие downloading/remuxing в очередь
ClaimQueuedOrder(ctx)  // взять следующую по priority DESC, created_at (SKIP LOCKED)
UpdateOrder(ctx,id,in) // прогресс/статус
EnqueueJob(...)        // превью/webcopy/HLS
```

`ClaimQueuedOrder` использует `FOR UPDATE SKIP LOCKED` — несколько воркеров (или
рестарт) не дерутся за одну задачу.

### 7.2 Процесс (`Worker.process`)

1. Проверяет magnet.
2. Создаёт папку `/srv/streams/{order_id}`.
3. `aria2.addUri` с magnet и каталогом; публичные трекеры подмешиваются
   (`trackerList`), потому что у magnet-ов rutor свои часто мертвы.
4. Опрашивает `tellStatus` раз в `PollAria`:
   - `complete`/`removed` — финал только когда нет хвостов `.aria2`; если
     метаданные завершились отдельным gid, воркер переключается на активный gid
     этой папки;
   - `error` — падение;
   - прогресс пишется в задачу (`downloading`);
   - нет прогресса дольше `NNIR_STALL_SECONDS` → ошибка «раздача без сидов или
     недоступна».
5. `finalize`:
   - собирает видеофайлы (`IsVideo`);
   - выбирает самый крупный (`PickMediaFile`);
   - `.mkv` → `RemuxMp4` (без перекодирования) и удаляет оригинал;
   - `DetectEpisodes` раскладывает по сезонам/сериям;
   - делает общий постер (`preview.jpg`);
   - пишет `status=ready`, `file_path`, `file_size`, `preview`, `files`;
   - ставит работы: `preview` всегда, `webcopy` при несовместимом звуке,
     `hls` при несовместимом видео или нескольких озвучках.

Статус `remuxing` в схеме объявлен, но воркер его не выставляет: remux идёт
внутри `finalize`, после чего сразу пишется `ready`. Если remux не удался,
заказ не падает — остаётся исходный `.mkv` со статусом `ready`.

### 7.3 Разбор серий (`DetectEpisodes`)

Приоритет правил:

1. `SxxExx`;
2. `NxMM`;
3. «серия N» / «ep N»;
4. число в имени;
5. номер из папки «Season 2».

Год (`1994`) и качество (`1080p`, `2160p`) серией не считаются. Файлы
сортируются по `(season, episode)`. Отсутствующие на диске файлы в список не
попадают — иначе плеер ищет пустоту.

### 7.4 «Заглянуть в раздачу»

`POST /internal/torrent/peek`:

1. `addUri` в режиме «только метаданные»;
2. ждёт появления `.torrent` в папке;
3. `ParseTorrent` (собственный bdecode) → имя, файлы, суммарный размер;
4. удаляет за собой `.torrent` и служебные файлы;
5. результат кладётся в `torrent_peek_cache` на сутки.

## 8. Медиа-работы

`media_jobs` (`kind`, `task_id`, `file`, `episode`, `status`,
`attempts`, `error`, `started_at`, `finished_at`, уникальность
`(kind, task_id, episode)`).

Воркеры (`RunJobs`) крутят цикл: `ClaimJob` (`SKIP LOCKED`) → `runJob` →
`FinishJob`. Состояние в Postgres, поэтому рестарт ничего не теряет; задачи,
застрявшие в `running`, после рестарта нужно вернуть в очередь вручную (SQL).

| Kind | Что делает | Результат |
|---|---|---|
| `preview` | кадр серии + общий постер заказа | `*.nnir-preview.jpg`, `preview.jpg` |
| `webcopy` | видео копируется, звук → AAC 2.0 | `<name>.web.mp4`, `mediaInfo.webcopy=done` |
| `hls` | HLS (при мультиозвучке — мастер с аудиогруппами) | `hls/<ep>/index.m3u8` или `master.m3u8`, `mediaInfo.hls` + `audio[]` |

`markMediaInfo` сливает отметки в `download_tasks.media_info`, откуда их читает
UI («готова браузерная копия», «есть выбор озвучки»).

Решение о работе принимается по кодекам (`NeedWebCopy`/`NeedHLS`), а не «на
всякий случай»: HLS для HEVC/мультиозвучки, AAC-копия для AC-3/DTS. Иначе
ffmpeg перекодировал бы весь каталог.

## 9. Артефакты и кеш ассетов

`POST /internal/assets/fetch {url, kind, owner, key}`:

1. скачивает файл (таймаут, ограничение размера);
2. считает sha256;
3. если такой sha уже есть в `artifacts` — возвращает существующий путь
   (дедупликация: один постер на несколько тайтлов не качается дважды);
4. иначе сохраняет в `NNIR_MEDIA_DIR/<kind>/<owner>/<key>.<ext>`, пишет строку
   в `artifacts` и возвращает URL `/media/<относительный путь>` (`sha256`,
   `bytes`, `reused`).

`servePoster` и `serveMedia` отдают файлы по белому списку расширений и
проверяют, что путь не выходит из `NNIR_MEDIA_DIR`.

## 10. Слой базы

| Тип | База | Назначение |
|---|---|---|
| `db.Store` | core (`nnir_core`) | полный CRUD старого режима: пользователи, сессии, каталог, заказы, артефакты, работы |
| `db.MediaStore` | `nnir_media` | задачи, файлы, работы, артефакты, кеш торрентов |
| `db.Tasks` | media + core | очередь скачивания и чтение задачи для стриминга |
| `db.Jobs` | media (+ core) | очередь работ |
| `db.Mirror` | media | двойная запись в переходном режиме |

`db.Migrate` применяет `schema.sql` (core) идемпотентно (`IF NOT EXISTS` +
`ALTER … IF NOT EXISTS`), версионирования нет. `OpenMedia` применяет
`media_schema.sql`. Ошибки зеркала не валят основной путь (пока это копия).

`OrderByID` собирает заказ для стриминга из `download_tasks` + `media_files`,
поэтому общая `orders` больше не читается.

## 11. Админские операции с файлами

- `POST /api/admin/upload` — принимает видео или zip (64 МБ на nginx), безопасно
  распаковывает (zip-slip), раскладывает в папку заказа, создаёт задачу
  (`CreateTask`), определяет серии и ставит работы.
- `POST /api/admin/orders/{id}/webcopy` — принудительно пересобрать браузерную
  копию (нужно старым заказам, чтобы появилось меню озвучек).
- `DELETE /api/admin/orders/{id}` (обслуживает «мозг») → `DELETE
  /internal/tasks/{id}`: data удаляет задачу, файлы и работы каскадом.

## 12. Тесты

```bash
cd data && go vet ./... && go test ./...
```

Покрыто:

- `torrent`: `DetectEpisodes` (SxxExx, год/качество, сезон из папки, удалённый
  файл), `PickMediaFile`, `IsVideo`;
- `api`: админские пути для чужих → 404, для админа → обработчик; стрим без
  входа → 401; переписывание плейлиста (сегменты, ключи, аудиогруппы); белый
  список путей HLS; выбор файла по номеру серии;
- `media`: WebVTT глав (включая пустой список и нулевую длину), `BrowserPlayable`
  (HEVC/AC-3 — нет), HLS с двумя дорожками (требует ffmpeg, иначе skip);
- `passwd`: совместимость хеша.

`make test` гоняет `go test ./...` и `ng build`.
