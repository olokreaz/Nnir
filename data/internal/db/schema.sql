-- Схема data-сервиса NNIR.
--
-- Владелец всех доменных данных: пользователи и сессии, каталог, избранное,
-- комментарии, прогресс просмотра, лента событий, заказы скачиваний с
-- метаданными файлов, артефакты (постеры/фоны/кадры/превью/HLS) и задания
-- на фоновую обработку медиа.
--
-- «Мозг» (backend на FastAPI) в эту базу не ходит: он работает через
-- внутренний HTTP-API с заголовком X-Data-Token.

CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    avatar_color  TEXT NOT NULL DEFAULT '#ff4d8d',
    is_admin      BOOLEAN NOT NULL DEFAULT FALSE,
    -- блокировка входа: сессии живут, но новые не выдаются и запросы отклоняются
    banned        BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS titles (
    id           TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    year         INTEGER NOT NULL DEFAULT 0,
    genre        TEXT NOT NULL DEFAULT '',
    rating       REAL NOT NULL DEFAULT 0,
    category     TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL DEFAULT '',
    poster       TEXT NOT NULL DEFAULT '',
    backdrop     TEXT NOT NULL DEFAULT '',
    duration     INTEGER,
    seasons      INTEGER,
    added_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    cast_list    JSONB NOT NULL DEFAULT '[]'::jsonb,
    tags         JSONB NOT NULL DEFAULT '[]'::jsonb,
    awards       JSONB NOT NULL DEFAULT '[]'::jsonb,
    stills       JSONB NOT NULL DEFAULT '[]'::jsonb,
    ai_summary   TEXT,
    featured     BOOLEAN NOT NULL DEFAULT FALSE,
    -- Внешние идентификаторы: нужны «мозгу» для обогащения и трекеров.
    imdb_id      TEXT NOT NULL DEFAULT '',
    tmdb_id      TEXT NOT NULL DEFAULT '',
    kp_id        TEXT NOT NULL DEFAULT '',
    shikimori_id TEXT NOT NULL DEFAULT '',
    -- Ответ OMDB лежит прямо на тайтле (раньше это была таблица omdb_cache):
    -- меньше join-ов на выдаче каталога.
    omdb          JSONB,
    omdb_fetched_at TIMESTAMPTZ,
    omdb_error    TEXT NOT NULL DEFAULT '',
    -- Резолв «русское название → IMDb id» через Wikidata (бывш. title_lookup).
    lookup_imdb_id    TEXT NOT NULL DEFAULT '',
    lookup_source     TEXT NOT NULL DEFAULT '',
    lookup_fetched_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_titles_title ON titles (lower(title));
CREATE INDEX IF NOT EXISTS idx_titles_year ON titles (year);

-- Внешние тайтлы, найденные поиском (OMDB/Shikimori), вне каталога.
CREATE TABLE IF NOT EXISTS external_titles (
    imdb_id      TEXT PRIMARY KEY,
    omdb         JSONB NOT NULL,
    poster_local TEXT NOT NULL DEFAULT '',
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    source_query TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS favorites (
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title_id   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, title_id)
);
CREATE INDEX IF NOT EXISTS idx_favorites_title ON favorites(title_id);

CREATE TABLE IF NOT EXISTS comments (
    id           TEXT PRIMARY KEY,
    title_id     TEXT NOT NULL,
    author_id    TEXT NOT NULL,
    author_name  TEXT NOT NULL,
    author_color TEXT NOT NULL DEFAULT '#ff4d8d',
    text         TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    likes        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_comments_title ON comments(title_id, created_at DESC);

CREATE TABLE IF NOT EXISTS watch_progress (
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title_id   TEXT NOT NULL,
    progress   INTEGER NOT NULL DEFAULT 0,
    episode    INTEGER NOT NULL DEFAULT 1,
    position   INTEGER NOT NULL DEFAULT 0,
    duration   INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, title_id)
);
CREATE INDEX IF NOT EXISTS idx_watch_user ON watch_progress(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS activity (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type       TEXT NOT NULL,              -- watch | order | favorite | magnet
    title_id   TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_activity_user ON activity(user_id, created_at DESC);

-- Заказы скачиваний: файл, серии, превью, прогресс. Создаёт «мозг»
-- (он ищет раздачу), но качает уже он же — сюда пишет прогресс.
CREATE TABLE IF NOT EXISTS orders (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title_id     TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL DEFAULT '',
    episode      INTEGER NOT NULL DEFAULT 1,
    source       TEXT NOT NULL DEFAULT '',
    magnet       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'queued',
    progress     REAL NOT NULL DEFAULT 0,
    file_path    TEXT NOT NULL DEFAULT '',
    file_size    BIGINT NOT NULL DEFAULT 0,
    preview      TEXT NOT NULL DEFAULT '',
    error        TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    alternatives JSONB NOT NULL DEFAULT '[]'::jsonb,
    torrent_size BIGINT NOT NULL DEFAULT 0,
    files        JSONB NOT NULL DEFAULT '[]'::jsonb,
    media_info   JSONB
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

-- Артефакты на диске: постеры, фоны, кадры, превью-тайлы, веб-копии, HLS.
-- Одна запись = один файл; sha256 нужен, чтобы не качать одно и то же дважды.
CREATE TABLE IF NOT EXISTS artifacts (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,              -- poster | backdrop | still | thumb | preview | webcopy | hls
    owner      TEXT NOT NULL DEFAULT '',   -- title:<id> | order:<id> | ext:<imdb>
    key        TEXT NOT NULL DEFAULT '',   -- episode-3 | master | index | cover
    path       TEXT NOT NULL,              -- путь относительно NNIR_MEDIA_DIR
    mime       TEXT NOT NULL DEFAULT '',
    width      INTEGER,
    height     INTEGER,
    bytes      BIGINT NOT NULL DEFAULT 0,
    sha256     TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, owner, key)
);
CREATE INDEX IF NOT EXISTS idx_artifacts_sha ON artifacts(sha256);

-- Очередь фоновой обработки медиа (ffmpeg): превью, веб-копия, HLS.
CREATE TABLE IF NOT EXISTS media_jobs (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,             -- preview | webcopy | hls
    order_id    TEXT NOT NULL,
    file        TEXT NOT NULL DEFAULT '',
    episode     INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'queued',
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    UNIQUE (kind, order_id, file)
);
CREATE INDEX IF NOT EXISTS idx_jobs_pending ON media_jobs(status, id);

-- Ночное наполнение каталога (журнал и дедупликация) — таблицы «мозга»,
-- но живут здесь: backend без собственной БД.
CREATE TABLE IF NOT EXISTS discover_seen (
    source     TEXT NOT NULL,
    source_id  TEXT NOT NULL,
    title_id   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'seen',
    query      TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, source_id)
);

CREATE TABLE IF NOT EXISTS discover_runs (
    id          BIGSERIAL PRIMARY KEY,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    queries     INTEGER NOT NULL DEFAULT 0,
    found       INTEGER NOT NULL DEFAULT 0,
    added       INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    errors      TEXT NOT NULL DEFAULT ''
);

-- Кеш «заглянуть в торрент» (backend): magnet -> список файлов.
CREATE TABLE IF NOT EXISTS torrent_peek_cache (
    magnet     TEXT PRIMARY KEY,
    peek       JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Идемпотентные доработки схемы (для баз, созданных раньше).
ALTER TABLE media_jobs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
