# Разделение данных: у каждого сервиса своя БД

Postgres — это инфраструктура, а не часть «мозга» или `data`. Один сервер, **две
логические базы**: `nnir_core` (мозг) и `nnir_media` (data). У каждого сервиса свой
DSN и свои миграции; чужих таблиц никто не читает.

Причина именно такого деления: `data` не должен знать, что в каталоге миллион
тайтлов. Ему нужно знать, **что качать, что стоит в очереди, что одобрено, на какой
стадии конвертация и что уже лежит на диске** — и всё это ради стриминга.

## nnir_core — домен «что есть и чего хочет человек» (владелец: мозг)

```
users            учётки, флаги, pbkdf2-хеши
sessions         сессии веб-клиента
titles           каталог (255 сейчас, потенциально миллионы)
external_titles  карточки из TMDB/КП/Shikimori, ещё не скачанные
favorites        избранное
comments         комментарии
watch_progress   позиция просмотра по серии
activity         лента событий
orders           заказ: кто, какой тайтл, какая серия, статус для UI
discover_runs    прогоны ночного наполнения
discover_seen    что уже показывали
```

Мозг: TMDB/КП/OMDB/Shikimori, ночное наполнение, поиск, рекомендации, права,
модерация. Он же единственный писатель в этих таблицах.

## nnir_media — домен «качать, хранить, конвертировать, отдавать» (владелец: data)

```
download_tasks   id (= id заказа), owner_id, source (magnet/url), priority,
                 status (queued/downloading/remuxing/ready/error/cancelled),
                 progress, attempts, files jsonb, error, created/updated/completed
media_files      task_id, rel, size, episode, codec_v, codec_a, has_audio
media_jobs       task_id, kind (preview|webcopy|hls), path, episode, status,
                 attempts, error, started_at, finished_at
assets           sha256, path, mime, bytes  — постеры, превью, кадры
```

`title_id` хранится как непрозрачная строка для логов и удобства, но `data` не
делает по нему выборок в каталог и не знает названий.

## Контракт между сервисами

`data` (заголовок `X-Data-Token`):

```
POST /internal/tasks                 {id, owner, source, priority, title_hint}
POST /internal/tasks/{id}/priority   {priority}
POST /internal/tasks/{id}/cancel
GET  /internal/tasks/{id}            статус, прогресс, файлы, готовность HLS/превью
GET  /internal/inventory/{id}        что физически лежит: файлы, размеры, дорожки
GET  /internal/capabilities          свободное место, лимит воркеров ffmpeg, HLS on/off
```

Стриминг остаётся на `data` без изменений: `/api/stream/{id}.mp4`, `/episode-preview`,
`/chapters`, `/hls/*` — это его работа и его файлы.

Сессии: мозг выдаёт **подписанный токен** (HMAC, общий секрет из env). `data`
проверяет подпись локально и сверяет `owner_id` с задачей — похода в чужую БД нет.

## Порядок миграции (без big-bang)

1. Создать `nnir_media` со схемой выше; `data` получает второй DSN и пишет
   задачи/задания туда параллельно с текущими таблицами.
2. Переключить торрент-воркер и медиа-задачи на `nnir_media`, убрать запись в `core`.
3. Мозг создаёт задачи через `POST /internal/tasks` вместо `INSERT INTO orders`.
4. Мозг начинает читать и писать свой домен сам (`asyncpg`): nginx переключает
   `/api/auth`, `/api/orders`, `/api/favorites`, `/api/comments`, `/api/watch`,
   `/api/activity`, `/api/admin/*` с `data` на `api`.
5. `data` теряет доступ к `nnir_core`; из его кода удаляются `titles`, `users`,
   `orders`, каталог, авторизация (~4 тыс. строк Go).

После шага 5: `data` — ~1.3 тыс. строк тяжёлого кода и своя база; его можно унести
на другую машину, поменяв только `NNIR_DATA_URL`.

## Почему это вообще возможно дёшево

Тяжёлая часть `data` уже почти не зависит от каталога. Воркеру нужны ровно пять
операций: `RequeueStale`, `ClaimQueuedOrder`, `UpdateOrder`, `EnqueueJob` и чтение
заказа по id для стриминга. Ни `titles`, ни `users`, ни `favorites` он не трогает —
всё это обслуживает CRUD-слой, который переезжает в мозг.

## Риски и как их гасим

- **Два писателя на переходном этапе.** Правило: `nnir_core` пишет только мозг,
  `nnir_media` пишет только `data`. Двойная запись живёт ровно между шагами 1–3.
- **Стриминг и права.** Вместо общей таблицы `sessions` — подписанный токен; `data`
  не ходит за авторизацией никуда.
- **Прогресс и статусы.** Источник правды по прогрессу — `data` (`/internal/tasks`),
  мозг опрашивает активные заказы или принимает hook; в `orders` держит только то,
  что показывает UI.
- **Миграция данных.** Уже накопленное (255 тайтлов, 2 заказа, 709 постеров)
  переносится `INSERT … SELECT` в рамках шага 1–3, без простоя.
