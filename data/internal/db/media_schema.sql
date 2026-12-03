-- Схема базы nnir_media — собственность сервиса data.
--
-- Здесь только то, что нужно тяжёлой части: что качать, что в очереди, на какой
-- стадии конвертация, что уже лежит на диске. Каталога (titles), пользователей,
-- избранного и комментариев тут нет и не будет: data про них не знает.
--
-- Владелец записи — только data. Мозг читает это через /internal/tasks/*, а не SQL.

CREATE TABLE IF NOT EXISTS download_tasks (
    id           TEXT PRIMARY KEY,              -- совпадает с id заказа в nnir_core
    owner_id     TEXT NOT NULL DEFAULT '',      -- чей заказ; нужен для проверки прав на стрим
    title_hint   TEXT NOT NULL DEFAULT '',      -- для логов и имён папок, не для выборок
    source       TEXT NOT NULL DEFAULT '',      -- что качать: magnet (или http-ссылка); метка трекера живёт в заказе
    episode      INTEGER NOT NULL DEFAULT 1,     -- какая серия заказана
    torrent_size BIGINT NOT NULL DEFAULT 0,      -- размер раздачи, если известен
    priority     INTEGER NOT NULL DEFAULT 0,     -- больше = качать раньше
    status       TEXT NOT NULL DEFAULT 'queued', -- queued|downloading|remuxing|ready|error|cancelled
    progress     REAL NOT NULL DEFAULT 0,
    attempts     INTEGER NOT NULL DEFAULT 0,
    file_path    TEXT NOT NULL DEFAULT '',      -- основной файл для стриминга
    file_size    BIGINT NOT NULL DEFAULT 0,
    preview      TEXT NOT NULL DEFAULT '',      -- путь превью относительно /srv/media
    error        TEXT NOT NULL DEFAULT '',
    media_info   JSONB,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_tasks_queue ON download_tasks(status, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON download_tasks(owner_id, created_at DESC);

-- Файлы задачи: одна строка = один эпизод/файл, который реально лежит на диске.
CREATE TABLE IF NOT EXISTS media_files (
    id          BIGSERIAL PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES download_tasks(id) ON DELETE CASCADE,
    rel         TEXT NOT NULL,                  -- путь относительно /srv/streams
    size        BIGINT NOT NULL DEFAULT 0,
    episode     INTEGER NOT NULL DEFAULT 0,
    duration    REAL NOT NULL DEFAULT 0,
    codec_v     TEXT NOT NULL DEFAULT '',
    codec_a     TEXT NOT NULL DEFAULT '',
    has_audio   BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (task_id, rel)
);

-- Очередь фоновых работ: превью, веб-копия, HLS. Форма совпадает с прежней
-- media_jobs, чтобы воркер переехал без переписывания логики.
CREATE TABLE IF NOT EXISTS media_jobs (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,                  -- preview | webcopy | hls
    task_id     TEXT NOT NULL REFERENCES download_tasks(id) ON DELETE CASCADE,
    file        TEXT NOT NULL DEFAULT '',
    episode     INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'queued', -- queued|running|done|error
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    UNIQUE (kind, task_id, episode)
);
CREATE INDEX IF NOT EXISTS idx_media_jobs_pending ON media_jobs(status, id);

-- Артефакты на диске: постеры, фоны, кадры, веб-копии. sha256 нужен, чтобы не
-- скачивать одно и то же дважды.
CREATE TABLE IF NOT EXISTS assets (
    id         BIGSERIAL PRIMARY KEY,
    sha256     TEXT NOT NULL UNIQUE,
    path       TEXT NOT NULL,
    mime       TEXT NOT NULL DEFAULT '',
    bytes      BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Догоняющие миграции для уже созданных баз (CREATE TABLE IF NOT EXISTS не меняет
-- существующую таблицу).
ALTER TABLE download_tasks ADD COLUMN IF NOT EXISTS episode INTEGER NOT NULL DEFAULT 1;
ALTER TABLE download_tasks ADD COLUMN IF NOT EXISTS torrent_size BIGINT NOT NULL DEFAULT 0;

-- Артефакты (постеры, кадры, веб-копии, HLS) — те же поля, что в прежней
-- таблице artifacts: пути и sha256 нужны, чтобы не качать одно и то же дважды.
CREATE TABLE IF NOT EXISTS artifacts (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    owner      TEXT NOT NULL DEFAULT '',
    key        TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL,
    mime       TEXT NOT NULL DEFAULT '',
    width      INTEGER,
    height     INTEGER,
    bytes      BIGINT NOT NULL DEFAULT 0,
    sha256     TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_artifacts_sha ON artifacts(sha256);

-- Кеш «заглянуть в торрент»: magnet → список файлов. Живёт рядом с задачами.
CREATE TABLE IF NOT EXISTS torrent_peek_cache (
    magnet     TEXT PRIMARY KEY,
    peek       JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
