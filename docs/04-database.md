# 04. Базы данных

Postgres — инфраструктура, а не «мозг» и не `data`. Один экземпляр PostgreSQL 17
держит **две логические базы** с разными владельцами:

| Логическая | Физически (по умолчанию) | Владелец | Кто пишет |
|---|---|---|---|
| `nnir_core` | база `nnir` (`NNIR_PG_DB`) | «мозг» (`api`) | только `api` (asyncpg) |
| `nnir_media` | база `nnir_media` (`NNIR_PG_MEDIA_DB`) | `data` | только `data` (pgx) |

Домены специально разделены: `data` не должен знать, что в каталоге миллион
тайтлов, а «мозгу» не нужны прогресс загрузки и пути файлов. История переезда —
[ARCH-SPLIT.md](ARCH-SPLIT.md).

Интерактивная схема всех таблиц — [diagrams/database-erd.html](diagrams/database-erd.html).

```
        nnir_core                         nnir_media
  ┌───────────────────┐             ┌────────────────────┐
  │ users             │             │ download_tasks     │
  │ sessions          │             │ media_files        │
  │ titles            │   id заказа │ media_jobs         │
  │ external_titles   │◄───────────►│ artifacts          │
  │ favorites         │  (строка,   │ assets             │
  │ comments          │   не FK)    │ torrent_peek_cache │
  │ watch_progress    │             └────────────────────┘
  │ activity          │
  │ orders            │
  │ discover_seen     │
  │ discover_runs     │
  │ media_jobs (legacy)│
  │ stats_snapshots   │
  └───────────────────┘
```

Связь между базами — только идентификатор заказа `id` (например `d-1a2b3c4d5e6f7a8b`).
Никаких внешних ключей через базы нет.

## 1. nnir_core

Создаётся `data` при старте (`data/internal/db/schema.sql`, идемпотентно),
таблицу `stats_snapshots` создаёт сам «мозг» на старте
(`core_db.ensure_stats_schema`).

### users

| Поле | Тип | Смысл |
|---|---|---|
| `id` | TEXT PK | `u-…` |
| `name` | TEXT NOT NULL | 1–60 символов |
| `email` | TEXT NOT NULL UNIQUE | нормализуется в нижний регистр |
| `password_hash` | TEXT NOT NULL | `hex(salt)$hex(pbkdf2)` |
| `avatar_color` | TEXT DEFAULT `#ff4d8d` | цвет аватара |
| `is_admin` | BOOLEAN DEFAULT false | права |
| `banned` | BOOLEAN DEFAULT false | блокировка входа и сессий |
| `created_at` | TIMESTAMPTZ DEFAULT now() | |

### sessions

| Поле | Тип | Смысл |
|---|---|---|
| `token` | TEXT PK | `tok-…` (24 случайных байта) |
| `user_id` | TEXT FK → users ON DELETE CASCADE | |
| `created_at` | TIMESTAMPTZ | |

Индекс `idx_sessions_user (user_id)`. Сессии — «общая» таблица: `data` спрашивает
их у «мозга» через `/internal/session`.

### titles

Каталог. Одна строка — один тайтл, включая обогащение и внешние id.

| Поле | Тип | Смысл |
|---|---|---|
| `id` | TEXT PK | `kuhnya`, `shi-…`, `tt…` |
| `title` | TEXT NOT NULL | русское/основное название |
| `year` | INTEGER DEFAULT 0 | |
| `genre` | TEXT DEFAULT '' | строка «драма, триллер» |
| `rating` | REAL DEFAULT 0 | |
| `category` | TEXT DEFAULT '' | `classic \| rus \| anime \| series` |
| `description` | TEXT | |
| `poster` | TEXT | путь `/posters/…` |
| `backdrop` | TEXT | фон |
| `duration` | INTEGER NULL | минуты (фильм) |
| `seasons` | INTEGER NULL | сезоны (сериал) |
| `added_at` | TIMESTAMPTZ | «Новинки» |
| `cast_list` | JSONB `[]` | актёры |
| `tags` | JSONB `[]` | жанровые метки |
| `awards` | JSONB `[]` | награды |
| `stills` | JSONB `[]` | кадры |
| `ai_summary` | TEXT NULL | краткий обзор |
| `featured` | BOOLEAN | «выбор редакции» |
| `imdb_id`, `tmdb_id`, `kp_id`, `shikimori_id` | TEXT | внешние id |
| `omdb` | JSONB NULL | ответ OMDB целиком (вместо отдельной таблицы кеша) |
| `omdb_fetched_at` | TIMESTAMPTZ | когда обновляли OMDB |
| `omdb_error` | TEXT | последняя ошибка OMDB |
| `lookup_imdb_id`, `lookup_source`, `lookup_fetched_at` | TEXT/TIMESTAMPTZ | резолв «русское название → IMDb» через Wikidata |

Индексы: `idx_titles_title (lower(title))`, `idx_titles_year (year)`.

`likes` в API считается как `COUNT(favorites)`, а не хранится в `titles`.

### external_titles

Карточки, найденные поиском, но ещё не скачанные (OMDB/Shikimori).

| Поле | Тип | Смысл |
|---|---|---|
| `imdb_id` | TEXT PK | `tt…` или `shi-…` |
| `omdb` | JSONB NOT NULL | нормализованная карточка |
| `poster_local` | TEXT | локальный постер |
| `fetched_at` | TIMESTAMPTZ | |
| `source_query` | TEXT | чем нашли |

### favorites

| Поле | Тип | Смысл |
|---|---|---|
| `user_id` | TEXT FK → users CASCADE | |
| `title_id` | TEXT | без FK: тайтл может быть внешним |
| `created_at` | TIMESTAMPTZ | |

PK `(user_id, title_id)`, индекс `idx_favorites_title (title_id)` — для подсчёта
лайков.

### comments

| Поле | Тип |
|---|---|
| `id` | TEXT PK (`c-…`) |
| `title_id` | TEXT |
| `author_id` | TEXT |
| `author_name` | TEXT |
| `author_color` | TEXT |
| `text` | TEXT (1–1000) |
| `created_at` | TIMESTAMPTZ |
| `likes` | INTEGER DEFAULT 0 |

Индекс `idx_comments_title (title_id, created_at DESC)`.

### watch_progress

| Поле | Тип |
|---|---|
| `user_id` | TEXT FK → users CASCADE |
| `title_id` | TEXT |
| `progress` | INTEGER 0–100 |
| `episode` | INTEGER ≥ 1 |
| `position` | INTEGER, секунды |
| `duration` | INTEGER, секунды |
| `updated_at` | TIMESTAMPTZ |

PK `(user_id, title_id)` — upsert; индекс `idx_watch_user (user_id,
updated_at DESC)`.

### activity

| Поле | Тип |
|---|---|
| `id` | BIGSERIAL PK |
| `user_id` | TEXT FK → users CASCADE |
| `type` | TEXT: `watch \| order \| favorite \| magnet` |
| `title_id` | TEXT DEFAULT '' |
| `detail` | TEXT DEFAULT '' (≤120 символов в API) |
| `created_at` | TIMESTAMPTZ |

Индекс `idx_activity_user (user_id, created_at DESC)`. Используется и лентой
пользователя, и статистикой (`activity` за сутки в срезе).

### orders

Строка заказа — «что человек попросил», без путей к файлам.

| Поле | Тип | Смысл |
|---|---|---|
| `id` | TEXT PK | `d-…`, совпадает с `download_tasks.id` |
| `user_id` | TEXT FK → users CASCADE | |
| `title_id` | TEXT | |
| `title` | TEXT | название раздачи/тайтла |
| `episode` | INTEGER DEFAULT 1 | |
| `source` | TEXT | трекер |
| `magnet` | TEXT | выбранная раздача |
| `status` | TEXT DEFAULT `queued` | `pending_approval`, `queued`, `downloading`, `remuxing`, `ready`, `error`, `rejected`, `cancelled` |
| `progress` | REAL 0..1 | дубль для UI |
| `file_path`, `file_size`, `preview`, `error` | | дубли для UI |
| `created_at`, `updated_at` | TIMESTAMPTZ | |
| `alternatives` | JSONB `[]` | другие magnet-ы |
| `torrent_size` | BIGINT | размер раздачи |
| `files` | JSONB `[]` | серии (копия из задачи) |
| `media_info` | JSONB | HLS/озвучки/webcopy |

Индексы: `idx_orders_user (user_id, created_at DESC)`, `idx_orders_status
(status)`.

Источник правды по прогрессу и файлам — `nnir_media.download_tasks`; `orders`
держит то, что показывает UI. `GET /api/orders` сливает строку core с
`GET /internal/tasks`.

### discover_seen

Дедупликация ночного наполнения.

| Поле | Тип |
|---|---|
| `source` | TEXT — `tmdb \| kinopoisk \| shikimori \| omdb` |
| `source_id` | TEXT |
| `title_id` | TEXT DEFAULT '' |
| `status` | TEXT: `seen \| rejected` |
| `query` | TEXT — имя запроса |
| `created_at` | TIMESTAMPTZ |

PK `(source, source_id)`.

### discover_runs

Журнал прогонов: `id BIGSERIAL`, `started_at`, `finished_at`, `queries`,
`found`, `added`, `skipped`, `errors` (текст).

### media_jobs (историческая копия)

Осталась от прежней схемы: `kind`, `order_id`, `file`, `episode`, `status`,
`attempts`, `error`, `created_at`, `started_at`, `finished_at`, уникальность
`(kind, order_id, file)`. Очередь больше не читается отсюда — источник правды
`nnir_media.media_jobs`. Таблица оставлена для истории и переходного режима.

### Исторические таблицы core

`schema.sql` продолжает создавать `artifacts` и `torrent_peek_cache` в
`nnir_core` — они остались от версии до разделения. Рабочий код пишет и читает
одноимённые таблицы в `nnir_media`; core-копии не используются, но и не
удалены, чтобы старые базы открывались без миграции.

### stats_snapshots

Создаёт «мозг» (`core_db.ensure_stats_schema`), пишет раз в
`NNIR_STATS_INTERVAL_MIN`.

| Поле | Тип |
|---|---|
| `id` | BIGSERIAL PK |
| `taken_at` | TIMESTAMPTZ DEFAULT now() |
| `users`, `admins`, `banned` | INT |
| `titles` | INT |
| `favorites`, `comments`, `watch` | INT |
| `orders`, `active`, `pending`, `ready`, `errors`, `rejected` | INT |
| `bytes` | BIGINT — объём готового (data) |
| `jobs_queued`, `jobs_running`, `jobs_errors` | INT |
| `new_users`, `new_titles`, `new_orders` | INT — за 24 ч |
| `activity` | JSONB — `{watch: N, order: N, …}` за 24 ч |

Индекс `stats_snapshots_taken_idx (taken_at DESC)`. Старые срезы удаляются
(`NNIR_STATS_RETENTION_DAYS`, по умолчанию 90).

## 2. nnir_media

Создаётся `data` (`data/internal/db/media_schema.sql`). Владелец записи —
только `data`.

### download_tasks

| Поле | Тип | Смысл |
|---|---|---|
| `id` | TEXT PK | id заказа |
| `owner_id` | TEXT DEFAULT '' | чей заказ (проверка прав на стрим) |
| `title_hint` | TEXT | для логов и имён папок, не для выборок |
| `source` | TEXT | magnet/URL |
| `episode` | INTEGER DEFAULT 1 | |
| `torrent_size` | BIGINT | |
| `priority` | INTEGER DEFAULT 0 | больше = раньше |
| `status` | TEXT DEFAULT `queued` | `queued \| downloading \| remuxing \| ready \| error \| cancelled` |
| `progress` | REAL 0..1 | |
| `attempts` | INTEGER | |
| `file_path` | TEXT | основной файл |
| `file_size` | BIGINT | |
| `preview` | TEXT | путь относительно `/srv/media` |
| `error` | TEXT | |
| `media_info` | JSONB | `{hls, audio[], webcopy}` |
| `created_at`, `updated_at`, `completed_at` | TIMESTAMPTZ | |

Индексы:

- `idx_tasks_queue (status, priority DESC, created_at)` — выборка очереди;
- `idx_tasks_owner (owner_id, created_at DESC)` — список заказов.

### media_files

Одна строка = один файл/эпизод на диске.

| Поле | Тип |
|---|---|
| `id` | BIGSERIAL PK |
| `task_id` | TEXT FK → download_tasks CASCADE |
| `rel` | TEXT, путь относительно `/srv/streams` |
| `size` | BIGINT |
| `episode` | INTEGER |
| `duration` | REAL |
| `codec_v`, `codec_a` | TEXT |
| `has_audio` | BOOLEAN |
| `created_at` | TIMESTAMPTZ |

Уникальность `(task_id, rel)`.

### media_jobs

| Поле | Тип |
|---|---|
| `id` | BIGSERIAL PK |
| `kind` | TEXT: `preview \| webcopy \| hls` |
| `task_id` | TEXT FK → download_tasks CASCADE |
| `file` | TEXT |
| `episode` | INTEGER |
| `status` | TEXT: `queued \| running \| done \| error` |
| `attempts` | INTEGER |
| `error` | TEXT |
| `created_at`, `started_at`, `finished_at` | TIMESTAMPTZ |

Уникальность `(kind, task_id, episode)` — одну и ту же работу нельзя поставить
дважды. Индекс `idx_media_jobs_pending (status, id)` — для `ClaimJob`
(`FOR UPDATE SKIP LOCKED`).

### artifacts

Учёт файлов на диске: постеры, фоны, кадры, превью, webcopy, HLS.

| Поле | Тип |
|---|---|
| `id` | TEXT PK |
| `kind` | TEXT: `poster \| backdrop \| still \| thumb \| preview \| webcopy \| hls` |
| `owner` | TEXT: `title:<id> \| order:<id> \| ext:<imdb>` |
| `key` | TEXT: `episode-3 \| master \| index \| cover` |
| `path` | TEXT, относительно `NNIR_MEDIA_DIR` |
| `mime` | TEXT |
| `width`, `height` | INTEGER |
| `bytes` | BIGINT |
| `sha256` | TEXT |
| `source_url` | TEXT |
| `created_at` | TIMESTAMPTZ |

Индекс `idx_artifacts_sha (sha256)` — дедуп скачивания. Уникальности
`(kind, owner, key)` в `nnir_media` нет (она есть только в исторической
`nnir_core.artifacts`): дедупликация файлов идёт по sha256.

### assets

Оставшаяся в схеме таблица (`id BIGSERIAL`, `sha256 UNIQUE`, `path`, `mime`,
`bytes`, `created_at`). Текущий код пишет артефакты в `artifacts`; `assets`
сохранена для совместимости схемы и не используется.

### torrent_peek_cache

| Поле | Тип |
|---|---|
| `magnet` | TEXT PK |
| `peek` | JSONB — `{name, files[], size}` |
| `created_at` | TIMESTAMPTZ |

Читается не старше суток (`PeekGet`).

## 3. Кто что читает и пишет

| Операция | core | media |
|---|---|---|
| вход, регистрация, сессии | api пишет | — |
| каталог, жанры, поиск | api читает (снимок 20 с) | — |
| обогащение, наполнение | api пишет | — |
| избранное, комментарии, прогресс, лента | api пишет/читает | — |
| создание заказа | api пишет `orders` | data пишет `download_tasks` |
| прогресс скачивания | — | data пишет |
| список заказов | api читает + `data /internal/tasks` | data читает |
| модерация заказа | api пишет `orders` | data пишет `download_tasks` |
| стрим | — | data читает |
| превью/webcopy/HLS | — | data пишет |
| статистика | api пишет `stats_snapshots` | data отдаёт объём/очередь по HTTP |
| сессия для стрима | api читает | data спрашивает по HTTP |

## 4. Статусы

### Заказ (виден пользователю)

```
pending_approval ──approve──► queued ──claim──► downloading ──finalize──► ready
       │                                          │
       ├──reject──► rejected                      ├──stall 90 с / нет magnet / aria2──► error
       │                                          └──файл не найден──► error
       └──delete (пользователь)──► [строка удалена, задача cancelled]
rejected / error ──delete (пользователь)──► [строка удалена, задача cancelled]
error ──approve/PATCH (админ)──► queued
```

- `pending_approval` — тяжёлая раздача (≥ 50 ГБ) или явная просьба, ждёт админа;
- `queued` — задача в очереди;
- `downloading` — aria2 качает, `progress` растёт;
- `ready` — файл на диске, можно смотреть;
- `error` — понятный текст в `error` (нет сидов, aria2 недоступен, нет медиа);
- `rejected` — админ отказал;
- `cancelled` — пользователь удалил заказ. Отмена доступна только в
  `pending_approval`, `rejected`, `error`; из `queued`/`downloading`/`ready`
  заказ удаляет только админ (строка core + файлы data).

`remuxing` объявлен в схеме (`download_tasks.status`), и `RequeueStale`
возвращает такие задачи в очередь, но текущий воркер этот статус не пишет:
remux mkv→mp4 выполняется внутри `finalize`, после чего сразу ставится `ready`.
Если remux не удался, заказ всё равно становится `ready` — с исходным `.mkv`.

`error → queued` отдельной ручки повтора не имеет: помогает `approve`/`PATCH`
админа или `RequeueStale` при рестарте (он берёт только
`downloading`/`remuxing`).

### Работа

```
queued ──claim──► running ──► done
                      └──────► error (attempts сохраняется)
```

## 5. Миграции

Подхода «версии схемы» нет: обе схемы идемпотентны.

- `data/internal/db/schema.sql` — `CREATE TABLE IF NOT EXISTS`, индексы, затем
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS` для полей, появившихся позже
  (`media_jobs.attempts`).
- `data/internal/db/media_schema.sql` — то же для `nnir_media`, включая
  догоняющие `ALTER` (`download_tasks.episode`, `torrent_size`).
- `stats_snapshots` создаёт «мозг» (`CREATE TABLE IF NOT EXISTS` на старте), чтобы
  не зависеть от релиза data.

Правило при изменении схемы: добавить `CREATE TABLE IF NOT EXISTS`/`ALTER …
IF NOT EXISTS`, не удалять старые поля «молча»; ручки, которые перестали
использоваться, сначала отвечают 503/404, потом удаляются.

## 6. Типичные запросы

```sql
-- очередь скачивания
SELECT * FROM download_tasks
WHERE status = 'queued'
ORDER BY priority DESC, created_at
FOR UPDATE SKIP LOCKED
LIMIT 1;

-- состояние задач для UI
SELECT id, status, progress, file_path, file_size, preview, error, media_info
FROM download_tasks
WHERE id = ANY($1);

-- очередь ffmpeg
SELECT * FROM media_jobs WHERE status = 'queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1;

-- счётчики дашборда (core)
SELECT
  (SELECT COUNT(*) FROM users),
  (SELECT COUNT(*) FROM titles),
  (SELECT COUNT(*) FROM orders WHERE status IN ('queued','downloading')),
  (SELECT COUNT(*) FROM orders WHERE status = 'pending_approval');

-- прогресс пользователя
SELECT * FROM watch_progress WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 8;
```

## 7. Объёмы и обслуживание

- Каталог — сотни тайтлов (в README зафиксировано 255 на момент разделения),
  архитектурно рассчитан на миллионы: чтение идёт снимком, а не JOIN-ами.
- `streams` — самый большой каталог (фильмы и сериалы); в бэкап `media`
  (постеры, кадры, HLS) входит, `streams` — нет, его можно перекачать.
- `stats_snapshots` растёт на 96 строк в сутки при интервале 15 минут; чистка
  по `NNIR_STATS_RETENTION_DAYS`.
- `torrent_peek_cache` и кеши Redis — эфемерные, их потеря не критична.
- `pgdata` — том `pgdata` (или bind `/srv/nnir/pgdata` в разнесённом стенде).

Бэкап и восстановление: [07-deployment.md](07-deployment.md#9-бэкапы).
Диагностика «база недоступна»: [08-operations.md](08-operations.md).
