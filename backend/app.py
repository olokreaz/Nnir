"""NNIR — серверная часть (ПР3).

FastAPI + SQLite (std-модуль sqlite3, без ORM — SQL читается напрямую).
Таблицы:
  users          — аккаунты (пароль — pbkdf2-хеш)
  sessions       — активные токены (простой hex-токен; на ПР4 можно заменить на JWT)
  titles         — каталог: вся модель Title, массивы/объекты в JSON-колонках
  favorites      — лайк пользователя на тайтл (счётчик считается из этого)
  comments       — комментарии (автор из токена)
  watch_progress — «Продолжить просмотр» (перезапись с макс. 8 записей)

Статика (SPA, постеры, шрифты) отдаёт nginx; этот сервис — только JSON API.
Запуск:  uvicorn app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import urllib.parse
import urllib.request
import asyncio
import difflib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import snowballstemmer
from fastapi import Depends, FastAPI, File, Header, Cookie, HTTPException, Query, Response, status, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field

# Адаптеры торрент-трекеров (rutor, TPB-зеркала, nyaa, EZTV) — отдельный модуль.
from trackers import search_all_trackers
# Очередь заказов и торрент-движок («Заказать» → aria2 → плеер).
import subprocess
import downloader as DLMOD
from os import environ as _env

# --------------------------------------------------------------------------- #
#  Конфиг и подключение к БД
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
# БД кладём в /srv/data в контейнере (volume) или рядом с app.py локально.
DB_PATH = Path(os.environ.get("NNIR_DB", BASE_DIR / "data.db"))
# Каталожные данные для seed — берём из фронтового каталога (локально в site/public,
# в контейнере копируется рядом с app.py). Ищем по нескольким путям.
CATALOG_CANDIDATES = [
    BASE_DIR / "catalog.json",
    BASE_DIR.parent / "site" / "public" / "catalog.json",
    BASE_DIR / "data" / "catalog.json",
]
CATALOG_JSON = next((p for p in CATALOG_CANDIDATES if p.exists()), CATALOG_CANDIDATES[0])
# Любое изменение пути .db и .db-wal выносим в volume — держим папку БД отдельно.
DB_DIR = DB_PATH.parent
DB_DIR.mkdir(parents=True, exist_ok=True)

# ВАЖНО: в учебном проекте запасной ключ не нужен — сессийные токены
# генерируются случайно и хранятся в БД, подписи нет. Секрет не хардкодим.


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_db() -> sqlite3.Connection:
    """Прямое соединение (для роутов, которые не используют Depends)."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # busy_timeout: воркер скачивания и HTTP-запросы пишут в БД одновременно —
    # ждём освобождения блокировки, а не падаем с "database is locked".
    # (journal_mode=WAL переключается ОДИН раз в init_db — на каждом соединении
    #  PRAGMA journal_mode требует эксклюзивной блокировки и сам может упасть.)
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def get_db():
    """Соединение на HTTP-запрос. FastAPI гоняет sync-роуты в threadpool,
    поэтому sqlite-соединение должно переживать переключение потока
    (check_same_thread=False) и закрываться после ответа."""
    conn = open_db()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
#  Схема БД
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    email        TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    avatar_color TEXT NOT NULL,
    is_admin     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token    TEXT PRIMARY KEY,
    user_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS titles (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    year        INTEGER NOT NULL,
    genre       TEXT NOT NULL,
    rating      REAL NOT NULL,
    category    TEXT NOT NULL,
    description TEXT NOT NULL,
    poster      TEXT NOT NULL,
    duration    INTEGER,
    seasons     INTEGER,
    added_at    TEXT NOT NULL,
    cast_json      TEXT NOT NULL DEFAULT '[]',
    tags_json      TEXT NOT NULL DEFAULT '[]',
    awards_json    TEXT NOT NULL DEFAULT '[]',
    stills_json    TEXT NOT NULL DEFAULT '[]',
    ai_summary     TEXT,
    featured    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS favorites (
    user_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, title_id)
);

CREATE TABLE IF NOT EXISTS comments (
    id          TEXT PRIMARY KEY,
    title_id    TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    author_id   TEXT NOT NULL,
    author_name TEXT NOT NULL,
    author_color TEXT NOT NULL,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    likes       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS watch_progress (
    user_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title_id  TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    progress  INTEGER NOT NULL DEFAULT 0,
    episode   INTEGER NOT NULL DEFAULT 1,
    position  INTEGER NOT NULL DEFAULT 0,
    duration  INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, title_id)
);

-- Лента «Недавние»: события пользователя (magnet-клики, просмотры/заказы/лайки
-- живут в своих таблицах, но сюда пишутся для единого хронологического ряда).
CREATE TABLE IF NOT EXISTS activity (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type      TEXT NOT NULL,          -- watch | order | favorite | magnet
    title_id  TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_user ON activity(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS omdb_cache (
    title_id    TEXT PRIMARY KEY REFERENCES titles(id) ON DELETE CASCADE,
    omdb_json   TEXT NOT NULL,
    poster_local TEXT NOT NULL DEFAULT '',
    fetched_at  TEXT NOT NULL,
    error       TEXT
);

-- Внешние тайтлы, найденные через OMDB-поиск (по IMDb id). Отдельно от каталога,
-- чтобы поисковые результаты не засоряли главную. Постер — локальная копия.
CREATE TABLE IF NOT EXISTS external_titles (
    imdb_id     TEXT PRIMARY KEY,
    omdb_json   TEXT NOT NULL,
    poster_local TEXT NOT NULL DEFAULT '',
    fetched_at  TEXT NOT NULL,
    source_query TEXT NOT NULL DEFAULT ''
);

-- Кеш поисковых запросов (OMDB-поиск): query -> json-результат, TTL 25 мин.
CREATE TABLE IF NOT EXISTS search_cache (
    query       TEXT PRIMARY KEY,
    results_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Кеш поиска по торрент-трекерам: query -> json-результат, TTL 20 мин
-- (сиды/пиры устаревают быстро — кеш короткий).
CREATE TABLE IF NOT EXISTS torrent_cache (
    query       TEXT PRIMARY KEY,
    results_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Резолв «русское название → IMDb id» через Wikidata (без ключа). Кешируем,
-- чтобы не дёргать Wikidata на каждый обход каталога.
CREATE TABLE IF NOT EXISTS title_lookup (
    title_id   TEXT PRIMARY KEY,
    imdb_id    TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT 'wikidata',
    fetched_at TEXT NOT NULL
);

-- Ночное авто-наполнение: что уже видели у внешних источников (дедупликация).
-- Одна строка на (источник, внешний id): added — попал в каталог, seen —
-- найден и отклонён (фильтр/дубликат), rejected — не подошёл по данным.
CREATE TABLE IF NOT EXISTS discover_seen (
    source     TEXT NOT NULL,
    source_id  TEXT NOT NULL,
    title_id   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'seen',
    query      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (source, source_id)
);

-- Журнал ночных прогонов: сколько запросов, найдено, добавлено, ошибки.
CREATE TABLE IF NOT EXISTS discover_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    queries     INTEGER NOT NULL DEFAULT 0,
    found       INTEGER NOT NULL DEFAULT 0,
    added       INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    errors      TEXT NOT NULL DEFAULT ''
);
"""


def init_db() -> None:
    conn = open_db()
    # WAL один раз при старте (эксклюзивная операция — не на каждом коннекте):
    # воркер скачивания и HTTP-пишущие роуты работают без "database is locked".
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        pass
    conn.executescript(SCHEMA)
    # Таблицу downloads создаёт downloader (ORDER_SCHEMA), а миграция ниже её
    # уже трогает: на чистой БД и на базе «старше downloads» старт падал с
    # "no such table: downloads". Создаём схему заказов до миграций.
    conn.executescript(DLMOD.ORDER_SCHEMA)
    # Миграции: добавляем новые колонки в уже существующие таблицы.
    _migrate_add_columns(conn, "watch_progress", {
        "episode": "INTEGER NOT NULL DEFAULT 1",
        "position": "INTEGER NOT NULL DEFAULT 0",
        "duration": "INTEGER NOT NULL DEFAULT 0",
    })
    _migrate_add_columns(conn, "users", {
        "is_admin": "INTEGER NOT NULL DEFAULT 0",
    })
    _migrate_add_columns(conn, "downloads", {
        "alternatives_json": "TEXT NOT NULL DEFAULT '[]'",
        "torrent_size": "INTEGER NOT NULL DEFAULT 0",
        "files_json": "TEXT NOT NULL DEFAULT '[]'",
        # Браузерная копия (AAC) и разбор кодеков: см. backend/media.py.
        "web_path": "TEXT NOT NULL DEFAULT ''",
        "media_info": "TEXT NOT NULL DEFAULT ''",
    })
    # Внешние тайтлы (shi…/tt…) могут лайкаться и должны жить в избранном.
    # Старый FK на titles запрещал их сохранение, несмотря на get_external_title.
    _migrate_favorites_external_titles(conn)
    # Постеры из старого каталога записаны без ведущего слэша ('img/…'):
    # на вложенных маршрутах браузер считает их относительными и рисует 404.
    conn.execute(
        "UPDATE titles SET poster = '/' || poster "
        "WHERE poster <> '' AND poster NOT LIKE '/%' AND poster NOT LIKE 'http%'"
    )
    conn.commit()
    conn.close()


def _migrate_favorites_external_titles(conn: sqlite3.Connection) -> None:
    """Разрешить избранному ссылки на локальные и внешние (OMDB/Shikimori) тайтлы."""
    fks = conn.execute("PRAGMA foreign_key_list(favorites)").fetchall()
    if not any(r["table"] == "titles" for r in fks):
        return
    conn.execute("""CREATE TABLE favorites_new (
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, title_id)
    )""")
    conn.execute("INSERT OR IGNORE INTO favorites_new (user_id, title_id, created_at) "
                 "SELECT user_id, title_id, created_at FROM favorites")
    conn.execute("DROP TABLE favorites")
    conn.execute("ALTER TABLE favorites_new RENAME TO favorites")


def _migrate_add_columns(conn: sqlite3.Connection, table: str, cols: dict[str, str]) -> None:
    """ALTER TABLE ADD COLUMN для колонок, которых ещё нет (идемпотентно)."""
    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, ddl in cols.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


# --------------------------------------------------------------------------- #
#  Seed каталога из catalog.json (идемпотентный)
# --------------------------------------------------------------------------- #

def seed_titles() -> int:
    """Заполняет таблицу titles из catalog.json, если она пуста. Возвращает число вставленных."""
    if not CATALOG_JSON.exists():
        return 0
    data = json.loads(CATALOG_JSON.read_text(encoding="utf-8"))
    conn = open_db()
    count = conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
    if count > 0:
        conn.close()
        return 0

    for t in data:
        conn.execute(
            """INSERT INTO titles
               (id, title, year, genre, rating, category, description, poster,
                duration, seasons, added_at, cast_json, tags_json, awards_json,
                stills_json, ai_summary, featured)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                t["id"], t["title"], t["year"], t["genre"], t["rating"], t["category"],
                t.get("description", ""), t.get("poster", ""),
                t.get("duration"), t.get("seasons"),
                t.get("addedAt", now_iso()),
                json.dumps(t.get("cast", []), ensure_ascii=False),
                json.dumps(t.get("tags", []), ensure_ascii=False),
                json.dumps(t.get("awards", []), ensure_ascii=False),
                json.dumps(t.get("stills", []), ensure_ascii=False),
                t.get("aiSummary"),
                1 if t.get("featured") else 0,
            ),
        )
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0]
    conn.close()
    return total


# --------------------------------------------------------------------------- #
#  Поиск (ПР3): морфология, транслитерация, синонимы, все поля
# --------------------------------------------------------------------------- #
#
# Полноценный поиск поверх каталога:
#  - стемминг снежным комом для русского и английского — «инженерами» и
#    «инженер» дают один корень, «breaking» и «breaks» — тоже;
#  - транслитерация в обе стороны — запрос «interny» находит «Интерны»,
#    «аниме» находит «anime» (и наоборот);
#  - словарь синонимов — «смешной» находит «комедия», «боевик» — «экшен»;
#  - поиск по ВСЕМ текстовым полям: название, жанр, описание, актёры,
#    теги, номинации, AI-обзор;
#  - AND-логика по токенам запроса + релевантность (название > теги > описание).

_RU_STEMMER = snowballstemmer.stemmer("russian")
_EN_STEMMER = snowballstemmer.stemmer("english")

# Русская → латинская транслитерация (ГОСТ-подобная, нижний регистр).
_TRANSLIT_RU_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

# Обратная латинская → русская (упрощённо, для частых окончаний).
_TRANSLIT_LAT_RU = {
    "zh": "ж", "ts": "ц", "ch": "ч", "sh": "ш", "sch": "щ", "yu": "ю", "ya": "я",
    "kh": "х", "a": "а", "b": "б", "v": "в", "g": "г", "d": "д", "e": "е",
    "z": "з", "i": "и", "y": "ы", "k": "к", "l": "л", "m": "м", "n": "н",
    "o": "о", "p": "п", "r": "р", "s": "с", "t": "т", "u": "у", "f": "ф",
    "h": "х", "c": "ц",
}


def translit_ru_to_lat(text: str) -> str:
    """«интерны» → «interny»."""
    out = []
    for ch in text.lower():
        if ch in _TRANSLIT_RU_LAT:
            out.append(_TRANSLIT_RU_LAT[ch])
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return "".join(out)


def translit_lat_to_ru(text: str) -> str:
    """«interny» → «интерны» (жадные двусложные соответствия)."""
    out, i = [], 0
    lower = text.lower()
    while i < len(lower):
        for digraph in ("zh", "ts", "ch", "sh", "sch", "yu", "ya", "kh"):
            if lower.startswith(digraph, i):
                out.append(_TRANSLIT_LAT_RU[digraph])
                i += len(digraph)
                break
        else:
            out.append(_TRANSLIT_LAT_RU.get(lower[i], lower[i]))
            i += 1
    return "".join(out)


# Синонимы: каноническое слово → набор эквивалентов (все стемлятся при индексации).
_SYNONYMS: dict[str, list[str]] = {
    "комедия": ["смешн", "смешно", "юмор", "прикол", "комедийный", "весёлый", "смешной"],
    "боевик": ["экшен", "action", "боевой", "перестрелк"],
    "ужасы": ["хоррор", "horror", "страшн", "мистика", "жутк"],
    "фантастика": ["sci-fi", "scifi", "научная фантастика", "космос", "футур"],
    "драма": ["серьёзн", "мелодрама", "переживан"],
    "триллер": ["напряжённ", "саспенс", "suspense", "детективн"],
    "аниме": ["японская анимация", "анимация", "мультфильм"],
    "детектив": ["расследован", "загадк", "сыщик"],
    "фэнтези": ["fantasy", "магическ", "волшебн"],
    "исторический": ["историчн", "эпох"],
    "любовь": ["романтика", "романтическ", "влюблён"],
}

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+")

# Стоп-слова: не участвуют в поиске (шумовые токены в описаниях и тегах).
_STOPWORDS = {
    "и", "в", "во", "на", "по", "с", "со", "к", "ко", "у", "о", "об", "от",
    "из", "за", "для", "до", "про", "не", "ни", "что", "как", "так", "же",
    "а", "но", "или", "это", "тот", "то", "все", "всё", "его", "её", "их",
    "он", "она", "оно", "они", "мы", "вы", "ты", "я", "бы", "ли", "вот",
    "где", "когда", "потому", "чтобы", "между", "над", "под", "перед", "при",
    "a", "an", "the", "of", "in", "on", "to", "for", "with", "and", "or",
    "at", "by", "from", "as", "is", "it", "its",
}

# Минимальная длина корня для «префиксного» совпадения (иначе «и» зацепит всё).
_PREFIX_MIN_LEN = 4


def stem_token(token: str) -> str:
    """Корень токена: русский или английский стеммер + транслит-варианты."""
    if any("\u0400" <= ch <= "\u04ff" for ch in token):
        return _RU_STEMMER.stemWord(token)
    return _EN_STEMMER.stemWord(token)


def expand_token(token: str) -> set[str]:
    """Все варианты слова для сопоставления: стем, транслиты, синонимы."""
    token = token.lower()
    variants = {stem_token(token)}
    variants.add(token)
    ru_lat = translit_ru_to_lat(token).strip()
    if ru_lat and ru_lat != token:
        variants.add(stem_token(ru_lat))
        variants.add(ru_lat)
    lat_ru = translit_lat_to_ru(token).strip()
    if lat_ru and lat_ru != token:
        variants.add(stem_token(lat_ru))
        variants.add(lat_ru)
    # Синонимы: если токен сам является синонимом — добавляем канон; если канон — синонимы.
    for canon, syns in _SYNONYMS.items():
        if token in syns or token == canon:
            variants.add(stem_token(canon))
            for s in syns:
                variants.add(stem_token(s))
    return variants


def tokenize(text: str) -> list[str]:
    """Слова из текста (нижний регистр, без стоп-слов)."""
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


# Категории: код → русская метка (для поиска «сериал», «аниме», «классика»).
_CATEGORY_LABELS = {
    "classic": "классика старые фильмы советское кино",
    "rus": "российские сериалы русские",
    "anime": "аниме японская анимация",
    "series": "зарубежные сериалы иностранные сериалы",
}


def build_title_text(t: dict) -> str:
    """Все текстовые поля тайтла одним текстом для индексации."""
    parts = [
        t.get("title", ""),
        t.get("genre", ""),
        t.get("description", ""),
        _CATEGORY_LABELS.get(t.get("category", ""), t.get("category", "")),
    ]
    parts.extend(t.get("cast") or [])
    parts.extend(t.get("tags") or [])
    for a in t.get("awards") or []:
        parts.append(f"{a.get('award', '')} {a.get('category', '')}")
    if t.get("aiSummary"):
        parts.append(t["aiSummary"])
    return " ".join(parts)


def title_index(t: dict) -> dict[str, set[str]]:
    """Токены тайтла по полям: field -> набор вариантов (стем+транслит+синонимы)."""
    fields: dict[str, set[str]] = {}
    title_text = t.get("title", "")
    genre = t.get("genre", "")
    tags = t.get("tags") or []
    rest = build_title_text(t)
    # Убираем из «всего» поля, продублированные в сильных — вес неважен, важна карта.
    fields["title"] = set(tokenize(title_text))
    fields["genre"] = set(tokenize(genre))
    fields["tags"] = set(tokenize(" ".join(tags)))
    fields["all"] = set(tokenize(rest))
    return fields


def _stem_match(query_variant: str, field_tokens: set[str]) -> bool:
    """Совпадает ли вариант запроса с корнем поля.
    Точное равенство — всегда; префиксное сравнение — только для достаточно
    длинных корней (иначе «и» зацепит «инженер», «интерны», «история»…)."""
    if query_variant in field_tokens:
        return True
    if len(query_variant) < _PREFIX_MIN_LEN:
        return False
    return any(
        len(s) >= _PREFIX_MIN_LEN and (s.startswith(query_variant) or query_variant.startswith(s))
        for s in field_tokens
    )


# Порог похожести для «названия с опечатками» (difflib ratio).
_FUZZY_RATIO = 0.72
# Стём-сравнение даёт короткие корни — случайные анаграммы близки, порог выше.
_FUZZY_STEM_RATIO = 0.80
# Для коротких токенов (1-2 буквы) fuzzy не применяем — слишком шумно.
_FUZZY_MIN_LEN = 4


def _fuzzy_match(query_token: str, field_tokens: set[str]) -> bool:
    """Частичное совпадение по похожести: «тажки» ~ «тяжкие», «интэрны» ~ «интерны».
    Сравнивает токен запроса с каждым токеном поля через difflib.SequenceMatcher,
    в т.ч. со стем-вариантами (но с более высоким порогом — иначе анаграммы
    вроде «тажк»~«атак» дают ложные срабатывания)."""
    if len(query_token) < _FUZZY_MIN_LEN:
        return False
    query_stem = stem_token(query_token)
    for s in field_tokens:
        if len(s) < _FUZZY_MIN_LEN:
            continue
        if not (set(query_token[:2]) & set(s[:2])):
            continue
        if difflib.SequenceMatcher(None, query_token, s).ratio() >= _FUZZY_RATIO:
            return True
        # Стеминг сокращает «тяжки»→«тяжк» и «тяжкие»→«тяжк» — похожесть растёт.
        if difflib.SequenceMatcher(None, query_stem, stem_token(s)).ratio() >= _FUZZY_STEM_RATIO:
            return True
    return False


# Частые опечатки: клавиатурный промах даёт лишнюю букву, удвоенную согласную
# («безработнный» → «безработный», «тетраддь» → «тетрадь») или «ъ/ь» вместо гласной.
_TYPO_SUBS = {
    "бб": "б", "вв": "в", "гг": "г", "дд": "д", "жж": "ж", "зз": "з",
    "кк": "к", "лл": "л", "мм": "м", "нн": "н", "пп": "п", "рр": "р",
    "сс": "с", "тт": "т", "фф": "ф", "хх": "х", "цц": "ц", "чч": "ч",
    "шш": "ш", "щщ": "щ", "ъь": "",
    "аа": "а", "ее": "е", "ии": "и", "оо": "о", "уу": "у", "ыы": "ы", "ээ": "э",
}


def _correct_typos(query: str) -> list[str]:
    """Возможные исправления запроса с опечатками (по убыванию правдоподобия).
    Сжимает повторяющиеся буквы: «безработнный»→«безработный», «тетраддь»→«тетрадь».
    Возвращает список кандидатов без исходного запроса (исходник — у самого вызывающего).
    """
    q = query.strip().lower()
    if len(q) < 3:
        return []
    # Кандидат 1 — самый вероятный: сжать любую повторяющуюся пару.
    fixed = q
    for pair, repl in _TYPO_SUBS.items():
        fixed = fixed.replace(pair, repl)
    cands = []
    if fixed != q:
        cands.append(fixed)
    # Кандидат 2 — убрать одну любую повторяющуюся букву (если пар было несколько).
    dedup = re.sub(r"(.)\1+", r"\1", q)
    if dedup != q and dedup != fixed:
        cands.append(dedup)
    return cands


def search_titles(rows: list[dict], query: str) -> list[dict]:
    """Ищет тайтлы по запросу, возвращает с сортировкой по релевантности."""
    q = query.strip().lower()
    if not q:
        return rows
    q_tokens = tokenize(q)
    if not q_tokens:
        return []

    # Предрасчёт вариантов каждого токена запроса.
    q_variants = [expand_token(t) for t in q_tokens]

    scored: list[tuple[int, dict]] = []
    for t in rows:
        idx = title_index(t)
        # Поля считаются сильными (название/теги/жанр) или слабыми (всё остальное).
        strong = idx["title"] | idx["tags"] | idx["genre"]
        weak = idx["all"]
        hit = 0
        strong_hits = 0
        for i, variants in enumerate(q_variants):
            q_token = q_tokens[i]
            if any(_stem_match(v, strong) for v in variants):
                hit += 1
                strong_hits += 1
                continue
            # Опечатки: похожее слово в названии/тегах/жанре.
            if _fuzzy_match(q_token, strong):
                hit += 1
                strong_hits += 1
                continue
            if any(_stem_match(v, weak) for v in variants) or _fuzzy_match(q_token, weak):
                hit += 1
        if hit == len(q_variants):
            # Релевантность: сильные поля важнее, длинные совпадения важнее.
            score = strong_hits * 3 + (hit - strong_hits)
            score += len(q)  # более специфичный запрос — выше
            scored.append((score, t))

    scored.sort(key=lambda p: (-p[0], -p[1].get("rating", 0)))
    return [t for _, t in scored]


# --------------------------------------------------------------------------- #
#  OMDB-обогащение каталога (lazy + фоновый таймер)
# --------------------------------------------------------------------------- #
# Реальные данные (постер, описание, рейтинг IMDb, актёры) подтягиваются из
# OMDB API для тех тайтлов, что там есть (см. backend/omdb.py — маппинг).
# Стратегия:
#   - lazy: при GET /api/titles проверяем свежесть кеша; если есть тайтлы без
#     данных или с устаревшим кешем — фоново (не блокируя ответ) обновляем;
#   - крон: фоновый таймер каждые OMDB_REFRESH_HOURS часов обходит каталог;
#   - ручной: POST /api/omdb/refresh.
# Постеры скачиваются к себе (backend/posters/) и раздаются как статика —
# сайт не зависит от внешней сети.

from omdb import OMDB_API, TITLE_MAP  # noqa: E402  (маппинг каталог -> OMDB-запрос)
import shikimori as SHIKI  # noqa: E402  (аниме: русские названия/описания, второй источник)
import wikidata as WIKI  # noqa: E402  (русское название -> IMDb id, без ключа)
import kinopoisk as KP  # noqa: E402  (российские фильмы/сериалы: Кинопоиск)
import tmdb as TMDB  # noqa: E402  (основной источник: кино, сериалы, аниме — ru-RU)
import discover as DISC  # noqa: E402  (ночное авто-наполнение: поисковые запросы по всем API)
import media as MEDIA  # noqa: E402  (веб-копия видео: AC-3/DTS → AAC, чтобы играло в браузере)


def _load_env_file(path: Path) -> None:
    """Подхватить KEY=VALUE из backend/omdb.env при локальном запуске.

    В docker ключ приходит через env_file в compose. Без этого локальный
    `uvicorn app:app` молча работал без обогащения: «ключ не задан».
    Переменные окружения, заданные снаружи, не перетираются.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(BASE_DIR / "omdb.env")

OMDB_KEY = os.environ.get("NNIR_OMDB_KEY", "").strip()
OMDB_REFRESH_HOURS = 6          # крон-период
OMDB_TIMEOUT_S = 12             # на запрос к API
# Постеры кладём рядом с БД (в контейнере — volume /srv/data), чтобы переживали пересоздание.
POSTERS_DIR = DB_DIR / "posters"
POSTERS_DIR.mkdir(exist_ok=True)

_omdb_refresh_lock = asyncio.Lock()  # не даём параллельных обходов
_omdb_refresh_task: asyncio.Task | None = None  # одна активная задача обхода
_main_loop: asyncio.AbstractEventLoop | None = None  # loop главного потока uvicorn


async def _refresh_all_guarded() -> dict:
    """Обход каталога с защитой от дублей: одна активная задача на процесс;
    повторные вызовы (ленивые триггеры из GET, крон поверх ручного refresh)
    пропускаются. Это защита от rate limit OMDB: даже при шквале запросов
    на сайте к API уходит не более одного обхода за раз."""
    global _omdb_refresh_task
    current = asyncio.current_task()
    if _omdb_refresh_task is not None and _omdb_refresh_task is not current and not _omdb_refresh_task.done():
        return {"updated": 0, "skipped": 0, "note": "обход уже идёт — пропущен"}
    if _omdb_refresh_task is None or _omdb_refresh_task.done():
        _omdb_refresh_task = current
    try:
        return await refresh_all()
    finally:
        if _omdb_refresh_task is current:
            _omdb_refresh_task = None


def _omdb_http_sync(params: dict) -> dict | None:
    """Синхронный запрос к OMDB API (вызывается в thread executor)."""
    if not OMDB_KEY:
        return None
    # Маппинг хранит читаемые ключи (title/year) — OMDB API ждёт t/y.
    q = {
        "t": params["title"],
        "y": params.get("year"),
        "plot": "full",     # полный сюжет для описания на детальной
        "apikey": OMDB_KEY,
    }
    url = OMDB_API + "?" + urllib.parse.urlencode({k: v for k, v in q.items() if v})
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("Response") == "True" else None
    except Exception:
        return None


async def _omdb_http(params: dict) -> dict | None:
    """Один запрос к OMDB без блокировки event loop (в thread executor)."""
    return await asyncio.to_thread(_omdb_http_sync, params)


def _omdb_by_id_sync(imdb_id: str) -> dict | None:
    """Запрос к OMDB по IMDb id (?i=tt…). Кино и сериалы, любой язык."""
    if not OMDB_KEY or not imdb_id:
        return None
    q = {"i": imdb_id, "plot": "full", "apikey": OMDB_KEY}
    url = OMDB_API + "?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("Response") == "True" else None
    except Exception:
        return None


async def _omdb_http_by_id(imdb_id: str) -> dict | None:
    return await asyncio.to_thread(_omdb_by_id_sync, imdb_id)


def _known_imdb_id(conn: sqlite3.Connection, title_id: str) -> str:
    row = conn.execute("SELECT imdb_id FROM title_lookup WHERE title_id = ?", (title_id,)).fetchone()
    return (row["imdb_id"] or "") if row else ""


def _remember_imdb_id(conn: sqlite3.Connection, title_id: str, imdb_id: str) -> None:
    """Кешируем резолв (в том числе пустой — чтобы не долбить Wikidata)."""
    conn.execute(
        "INSERT OR REPLACE INTO title_lookup (title_id, imdb_id, source, fetched_at) VALUES (?,?,?,?)",
        (title_id, imdb_id or "", "wikidata", now_iso()),
    )


def _download_poster_sync(url: str, catalog_id: str) -> str:
    """Синхронное скачивание постера (вызывается в thread executor)."""
    if not url or not url.startswith("http"):
        return ""
    try:
        ext = ".png" if "png" in url.lower() else ".jpg"
        target = POSTERS_DIR / f"{catalog_id}{ext}"
        req = urllib.request.Request(url, headers={"User-Agent": "NNIR/0.1 (student project)"})
        with urllib.request.urlopen(req, timeout=OMDB_TIMEOUT_S) as r:
            target.write_bytes(r.read())
        return f"/posters/{catalog_id}{ext}"
    except Exception:
        return ""


async def _download_poster(url: str, catalog_id: str) -> str:
    """Скачивание постера без блокировки event loop."""
    return await asyncio.to_thread(_download_poster_sync, url, catalog_id)


def _apply_omdb_to_title(t: dict, omdb: dict, poster_local: str) -> dict:
    """Обогащает тайтл данными OMDB, не трогая поля, которых в OMDB нет."""
    t["poster"] = poster_local if poster_local else t["poster"]
    if omdb.get("Plot") and omdb["Plot"] != "N/A":
        t["description"] = omdb["Plot"]
    if omdb.get("imdbRating") and omdb["imdbRating"] != "N/A":
        try:
            t["rating"] = round(float(omdb["imdbRating"]), 1)
        except ValueError:
            pass
    if omdb.get("Actors") and omdb["Actors"] != "N/A":
        t["cast"] = [a.strip() for a in omdb["Actors"].split(",")][:6]
    if omdb.get("Runtime") and omdb["Runtime"] != "N/A" and omdb.get("Type") == "movie":
        m = re.match(r"(\d+)", omdb["Runtime"])
        if m:
            t["duration"] = int(m.group(1))
    return t


def _looks_like_anime(omdb: dict) -> bool:
    """Классификация по OMDB: аниме = жанр Animation/Anime и страна Japan.

    Нужна для тайтлов, которые в каталоге помечены не как anime, но по факту
    аниме: их тоже индексируем из Shikimori (аниме-базы), а не только из OMDB.
    """
    genres = (omdb.get("Genre") or "").lower()
    country = (omdb.get("Country") or "").lower()
    return ("animation" in genres or "anime" in genres) and "japan" in country


# Категории, для которых Кинопоиск — основной источник: российский контент.
KP_PRIMARY_CATEGORIES = {"rus", "classic"}


async def _kp_lookup(catalog_id: str, row: sqlite3.Row) -> dict | None:
    """Тайтл из Кинопоиска по русскому названию + скачанный постер (или None)."""
    if not KP.available():
        return None
    title = (row["title"] or "").strip()
    if not title:
        return None

    films = await asyncio.to_thread(KP.search_sync, title)
    film = KP.best_match(films, title)
    if not film:
        return None

    poster = await _download_poster(
        film.get("posterUrl") or film.get("posterUrlPreview") or "", catalog_id + "-kp"
    )
    data = KP.to_title(film, poster)

    # В поисковой выдаче описание бывает обрезано/пустым — добираем полную карточку.
    if not data["description"] or not data["genre"]:
        full = await asyncio.to_thread(KP.film_sync, film.get("filmId"))
        if full:
            more = KP.to_title(full, poster)
            for field in ("description", "genre", "tags", "rating"):
                if not data.get(field) and more.get(field):
                    data[field] = more[field]
    return data


def _apply_kp_to_title(t: dict, kp: dict) -> dict:
    """Поля Кинопоиска поверх каталоговых: русское описание, жанр, оценка КП, постер."""
    if kp.get("description"):
        t["description"] = kp["description"]
    if kp.get("genre"):
        t["genre"] = kp["genre"]
    if kp.get("tags"):
        t["tags"] = kp["tags"]
    if kp.get("rating"):
        t["rating"] = kp["rating"]
    if kp.get("poster"):
        t["poster"] = kp["poster"]
    return t


async def _tmdb_lookup(catalog_id: str, row: sqlite3.Row,
                       conn: sqlite3.Connection | None = None) -> dict | None:
    """Тайтл из TMDB по названию каталога + скачанный к себе постер (или None).

    Ищем по русскому названию каталога: у TMDB есть и русские, и оригинальные
    имена, поэтому «Кухня», «Интерны», «Игра престолов» находятся без отдельных
    маппингов (в отличие от OMDB, где нужен английский TITLE_MAP).
    """
    if not TMDB.available():
        return None
    title = (row["title"] or "").strip()
    if not title:
        return None
    try:
        year = int(row["year"]) if row["year"] else None
    except (TypeError, ValueError):
        year = None

    items = await asyncio.to_thread(TMDB.search, title, year)
    found = TMDB.best_match(items, title, year)
    if not found:
        return None

    media_type = found.get("media_type") or ("tv" if found.get("name") else "movie")
    tmdb_id = found.get("id")
    full = (
        await asyncio.to_thread(TMDB.details, media_type, tmdb_id) if tmdb_id else None
    ) or found
    data = TMDB.to_title(full, media_type)

    # Постер тянем к себе: свой кеш живёт дольше внешних ссылок и не зависит
    # от доступности image.tmdb.org в момент показа страницы.
    poster_path = full.get("poster_path") or found.get("poster_path") or ""
    poster = await _download_poster(TMDB.poster_url(poster_path), catalog_id + "-tmdb")
    if poster:
        data["poster"] = poster

    # IMDb id из TMDB — бесплатный бонус: если понадобится OMDB по id, он уже есть.
    if conn is not None and data.get("imdb_id"):
        _remember_imdb_id(conn, catalog_id, data["imdb_id"])
    return data


def _apply_tmdb_to_title(t: dict, data: dict) -> dict:
    """Поля TMDB поверх каталоговых: описание на русском, жанр, оценка, актёры."""
    if data.get("description"):
        t["description"] = data["description"]
    if data.get("genre"):
        t["genre"] = data["genre"]
    if data.get("tags"):
        t["tags"] = data["tags"]
    if data.get("rating"):
        t["rating"] = data["rating"]
    if data.get("cast"):
        t["cast"] = data["cast"]
    if data.get("poster"):
        t["poster"] = data["poster"]
    if data.get("duration") and not t.get("duration"):
        t["duration"] = data["duration"]
    if data.get("year") and not t.get("year"):
        t["year"] = data["year"]
    return t


async def _shiki_enrich(catalog_id: str, conn: sqlite3.Connection, base: dict | None = None,
                        force: bool = False) -> dict | None:
    """Аниме-индексация: обогащение тайтла категории anime из Shikimori.

    Shikimori — русскоязычная аниме-база: русские названия, описания, жанры,
    постеры, оценки по сезонам. Для аниме это основной источник, поэтому
    вызывается и когда OMDB тайтл вообще не знает (обычное дело для аниме).
    Возвращает поля поверх base (уже применённого OMDB) или None, если тайтл
    не аниме / не нашёлся / сеть недоступна.
    """
    row = conn.execute("SELECT * FROM titles WHERE id = ?", (catalog_id,)).fetchone()
    if row is None or ((row["category"] or "") != "anime" and not force):
        return None
    shiki = await asyncio.to_thread(SHIKI.search_sync, (row["title"] or "").strip()[:60])
    if not shiki or not shiki[0].get("id"):
        return None
    # У Shikimori бывает заглушка ('missing_original.jpg') вместо постера —
    # берём первый результат, у которого постер реальный.
    candidate = next(
        (a for a in shiki if "missing_" not in ((a.get("image") or {}).get("original") or "")),
        shiki[0],
    )
    full = await asyncio.to_thread(SHIKI.title_sync, int(candidate["id"])) or candidate
    poster = await _download_poster(SHIKI._poster_url(full), catalog_id + "-shi")
    st = SHIKI.to_title(full, poster)

    t = dict(base or {})
    t["description"] = st["description"] or t.get("description", "")
    t["genre"] = st["genre"] or t.get("genre", "")
    t["tags"] = st["tags"] or t.get("tags", [])
    if st["poster"]:
        t["poster"] = st["poster"]
    if st["rating"]:
        t["rating"] = st["rating"]
    return t


async def refresh_single(catalog_id: str, conn: sqlite3.Connection) -> bool:
    """Обогащает один тайтл: OMDB (кино/сериалы) + Shikimori (аниме).

    Аниме индексируется из Shikimori даже при промахе OMDB — иначе тайтлы
    вроде «Тетради смерти» оставались бы с каталоговым описанием и постером.
    True — если хоть один источник дал данные.
    """
    row = conn.execute("SELECT * FROM titles WHERE id = ?", (catalog_id,)).fetchone()
    if row is None:
        return False
    params = TITLE_MAP.get(catalog_id)
    iso = now_iso()
    category = row["category"] or ""

    # 0. TMDB — основной источник для всех категорий: русское описание, жанры,
    #    оценка, постер и IMDb id одним запросом. Ищет по названию каталога,
    #    поэтому английские маппинги TITLE_MAP ему не нужны.
    tmdb = await _tmdb_lookup(catalog_id, row, conn)

    # 1. Кинопоиск — для российского контента (rus/classic), если TMDB пуст:
    #    русское описание, жанры, оценка КП, постер.
    kp = None
    if tmdb is None and category in KP_PRIMARY_CATEGORIES:
        kp = await _kp_lookup(catalog_id, row)

    omdb = None
    if tmdb is None and kp is None:
        omdb = await _omdb_http(params) if (params and OMDB_KEY) else None
        if omdb is None and OMDB_KEY:
            # Русские тайтлы OMDB по названию часто не находит («Кухня», «Интерны»,
            # «Универ»). Резолвим IMDb id через Wikidata (без ключа) и спрашиваем
            # OMDB по id — так находятся постер, рейтинг, жанр и актёры.
            imdb_id = _known_imdb_id(conn, catalog_id)
            if not imdb_id:
                imdb_id = await asyncio.to_thread(WIKI.resolve_imdb, (row["title"] or "").strip())
                _remember_imdb_id(conn, catalog_id, imdb_id)
                await asyncio.sleep(0.2)  # вежливость к Wikidata
            if imdb_id:
                omdb = await _omdb_http_by_id(imdb_id)
        # OMDB не дал ничего (или дал, но постер битый) — последний шанс Кинопоиск.
        if omdb is None:
            kp = await _kp_lookup(catalog_id, row)

    if tmdb is not None:
        conn.execute(
            "INSERT OR REPLACE INTO omdb_cache (title_id, omdb_json, poster_local, fetched_at) VALUES (?,?,?,?)",
            (
                catalog_id,
                json.dumps(
                    {"source": "tmdb", "tmdbId": tmdb.get("tmdbId"), "mediaType": tmdb.get("mediaType")},
                    ensure_ascii=False,
                ),
                tmdb.get("poster") or "",
                iso,
            ),
        )
        t = _apply_tmdb_to_title(title_row_to_dict(row, conn), tmdb)
    elif kp is not None:
        t = _apply_kp_to_title(title_row_to_dict(row, conn), kp)
        conn.execute(
            "INSERT OR REPLACE INTO omdb_cache (title_id, omdb_json, poster_local, fetched_at) VALUES (?,?,?,?)",
            (
                catalog_id,
                json.dumps({"source": "kinopoisk", "filmId": kp.get("filmId")}, ensure_ascii=False),
                kp.get("poster") or "",
                iso,
            ),
        )
    elif omdb is not None:
        poster = await _download_poster(omdb.get("Poster", ""), catalog_id)
        conn.execute(
            "INSERT OR REPLACE INTO omdb_cache (title_id, omdb_json, poster_local, fetched_at) VALUES (?,?,?,?)",
            (catalog_id, json.dumps(omdb, ensure_ascii=False), poster, iso),
        )
        t = _apply_omdb_to_title(title_row_to_dict(row, conn), omdb, poster)
    else:
        conn.execute(
            "INSERT OR REPLACE INTO omdb_cache (title_id, omdb_json, fetched_at, error) VALUES (?,?,?,?)",
            (catalog_id, "{}", iso, "not found or api error"),
        )
        t = title_row_to_dict(row, conn)

    # Аниме: второй (а для аниме — основной) источник, работает и без OMDB.
    # Классификация: категория anime ИЛИ источник говорит «анимация + Япония».
    anime_hint = (tmdb is not None and TMDB.looks_like_anime(tmdb)) or (
        omdb is not None and _looks_like_anime(omdb)
    )
    shiki = await _shiki_enrich(catalog_id, conn, t, force=anime_hint)
    if shiki:
        t = shiki

    enriched = tmdb is not None or omdb is not None or shiki is not None or kp is not None
    if enriched:
        conn.execute(
            "UPDATE titles SET description=?, rating=?, genre=?, cast_json=?, tags_json=?, poster=? WHERE id=?",
            (
                t["description"], t["rating"], t["genre"],
                json.dumps(t.get("cast", []), ensure_ascii=False),
                json.dumps(t.get("tags", []), ensure_ascii=False),
                abs_asset(t["poster"]), catalog_id,
            ),
        )
    conn.commit()
    return enriched


def _needs_refresh(conn: sqlite3.Connection) -> bool:
    """Пора ли обогащать: есть тайтлы маппинга без свежих данных, или в БД
    ссылка на постер, файла которого нет на диске (переезд volume, сбой
    скачивания) — такой постер надо перекачать, иначе картинка битая."""
    cutoff = datetime.now(timezone.utc).timestamp() - OMDB_REFRESH_HOURS * 3600
    # Проверяем ВСЕ тайтлы, а не только ручную карту TITLE_MAP: название
    # резолвится в IMDb id через Wikidata, поэтому обогащать можно любой.
    rows = conn.execute(
        "SELECT t.id, c.fetched_at FROM titles t "
        "LEFT JOIN omdb_cache c ON c.title_id = t.id"
    ).fetchall()
    for row in rows:
        if not row["fetched_at"]:
            return True
        try:
            fresh = datetime.fromisoformat(row["fetched_at"]).timestamp() >= cutoff
        except (ValueError, TypeError):
            return True
        # Промах тоже кешируется на крон-период, иначе фоновый обход идёт вечно
        # (аниме и редкие русские тайтлы OMDB не знает — обычное дело).
        if not fresh:
            return True
    for r in conn.execute("SELECT poster FROM titles WHERE poster LIKE '/posters/%'").fetchall():
        name = Path(r["poster"]).name
        if name and not (POSTERS_DIR / name).exists():
            return True
    return False


async def refresh_all() -> dict:
    """Фоновый обход: обогащает тайтлы, у которых кеш протух (идемпотентно).

    Свежие тайтлы пропускаем: при каталоге в сотни записей полный обход TDMB
    каждые 6 часов — это минуты работы и лишняя нагрузка на API.
    """
    async with _omdb_refresh_lock:
        conn = open_db()
        try:
            cutoff = datetime.now(timezone.utc).timestamp() - OMDB_REFRESH_HOURS * 3600
            rows = conn.execute(
                "SELECT t.id, c.fetched_at FROM titles t "
                "LEFT JOIN omdb_cache c ON c.title_id = t.id"
            ).fetchall()
            done = skipped = 0
            for row in rows:
                cid = row["id"]
                fetched = row["fetched_at"]
                try:
                    fresh = bool(fetched) and datetime.fromisoformat(fetched).timestamp() >= cutoff
                except (ValueError, TypeError):
                    fresh = False
                if fresh:
                    skipped += 1
                    continue
                try:
                    done += 1 if await refresh_single(cid, conn) else 0
                except Exception:
                    pass
                # Вежливая пауза между запросами к API (защита rate limit).
                await asyncio.sleep(0.3)
            return {"updated": done, "skipped": skipped}
        finally:
            conn.close()


def trigger_lazy_refresh() -> None:
    """Ленивый запуск обогащения из GET /api/titles: если нужен refresh —
    ставим ФОНОВУЮ задачу на главный loop (sync-роут бежит в threadpool,
    поэтому create_task напрямую нельзя). Ответ не блокируется, повторные
    вызовы не дублируют обход (guard в _refresh_all_guarded)."""
    if not (OMDB_KEY or TMDB.available()):
        return
    conn = open_db()
    try:
        if not _needs_refresh(conn):
            return
    finally:
        conn.close()
    loop = _main_loop
    if loop is None or loop.is_closed():
        return
    # is_refreshing: если задача уже выставлена (запуск/обход) — не спавним новую.
    if _omdb_refresh_task is not None and not _omdb_refresh_task.done():
        return
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_refresh_all_guarded()))
    except RuntimeError:
        pass  # loop закрывается между проверками — пропускаем


async def _periodic_omdb_refresh() -> None:
    """Крон внутри процесса: каждые OMDB_REFRESH_HOURS часов тихо обновляем.
    Идёт через guarded-обёртку — если прямо сейчас идёт lazy/ручной обход,
    крон пропустит свой цикл (не дублируем запросы к OMDB)."""
    while True:
        await asyncio.sleep(OMDB_REFRESH_HOURS * 3600)
        try:
            await _refresh_all_guarded()
        except Exception:
            pass  # тихий обход: сеть может отвалиться — сервер не роняем


# --------------------------------------------------------------------------- #
#  Ночное авто-наполнение каталога (поиск по всем API + дедупликация)
# --------------------------------------------------------------------------- #

DISCOVER_ENABLED = os.environ.get("NNIR_DISCOVER", "1").strip().lower() not in ("0", "off", "false", "no")
DISCOVER_HOUR = int(os.environ.get("NNIR_DISCOVER_HOUR", "3") or 3)
DISCOVER_MAX_NEW = int(os.environ.get("NNIR_DISCOVER_MAX", "60") or 60)
DISCOVER_MIN_YEAR = int(os.environ.get("NNIR_DISCOVER_MIN_YEAR", "1950") or 1950)
# Тестовый хук: прогон через N секунд после старта (0 — выключено).
DISCOVER_START_DELAY = int(os.environ.get("NNIR_DISCOVER_START_DELAY", "0") or 0)

_discover_lock = asyncio.Lock()  # один прогон за раз (ручной + ночной не пересекаются)

# Транслитерация для id: «Кухня» → kuhnya. id попадает в URL (/title/<id>),
# поэтому только latin/digit/дефис.
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _slugify(text: str, year: int = 0) -> str:
    """Название → латинский slug для URL тайтла."""
    low = (text or "").lower().replace("ё", "е")
    slug = "".join(_TRANSLIT.get(ch, ch) for ch in low)
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
    if not slug:
        slug = "title"
    return f"{slug}-{year}" if year else slug


def _unique_title_id(conn: sqlite3.Connection, title: str, year: int) -> str:
    """Свободный id: базовый slug, при коллизии — slug-2, slug-3, …"""
    base = _slugify(title, year)
    candidate, n = base, 2
    while conn.execute("SELECT 1 FROM titles WHERE id = ?", (candidate,)).fetchone():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


async def run_discovery(*, max_new: int | None = None, page_offset: int | None = None) -> dict:
    """Один прогон наполнения: все доступные запросы → новые тайтлы в каталог.

    Дедупликация двухуровневая:
      1. `discover_seen` — (источник, внешний id): один и тот же тайтл не
         добавляется повторно, даже если его нашли два разных запроса;
      2. каталог — совпадение `lower(title)` + `year`: ловит дубликаты,
         пришедшие из разных API под разными id.
    """
    limit = DISCOVER_MAX_NEW if max_new is None else max_new
    # Сдвиг страниц по дню года: каждую ночь выборка другая, а не вечный топ-1.
    offset = page_offset if page_offset is not None else 1 + (datetime.now().timetuple().tm_yday % 3)

    async with _discover_lock:
        conn = open_db()
        # Прогон длинный, а рядом пишут воркер заказов и обогащение: ждём
        # блокировку дольше обычного вместо падения на первом INSERT.
        conn.execute("PRAGMA busy_timeout = 60000")
        started = now_iso()
        run_id = conn.execute("INSERT INTO discover_runs (started_at) VALUES (?)", (started,)).lastrowid
        conn.commit()

        queries = DISC.available_queries()
        # Квота на запрос: иначе первый же TMDB-поиск съедает весь лимит и
        # аниме/русские сериалы/Кинопоиск в каталог не попадают.
        per_query = max(2, -(-limit // max(1, len(queries)))) if limit else 0
        found = added = skipped = 0
        errors: list[str] = []
        new_ids: list[str] = []

        for query in queries:
            added_before = added
            try:
                candidates = await asyncio.to_thread(DISC.fetch, query, offset)
            except Exception as exc:  # сеть/лимит API — идём дальше
                errors.append(f"{query['name']}: {type(exc).__name__}")
                continue
            found += len(candidates)

            for cand in candidates:
                if added >= limit or (per_query and added - added_before >= per_query):
                    break
                source_id = (cand.get("source_id") or "").strip()
                title = (cand.get("title") or "").strip()
                try:
                    year = int(cand.get("year") or 0)
                except (TypeError, ValueError):
                    year = 0
                if not source_id:
                    continue
                if conn.execute(
                    "SELECT 1 FROM discover_seen WHERE source = ? AND source_id = ?",
                    (cand["source"], source_id),
                ).fetchone():
                    skipped += 1
                    continue
                if not title or year < DISCOVER_MIN_YEAR:
                    conn.execute(
                        "INSERT OR IGNORE INTO discover_seen (source, source_id, status, query, created_at) "
                        "VALUES (?,?,?,?,?)",
                        (cand["source"], source_id, "rejected", query["name"], now_iso()),
                    )
                    skipped += 1
                    continue
                dup = conn.execute(
                    "SELECT id FROM titles WHERE lower(title) = ? AND year = ?", (title.lower(), year)
                ).fetchone()
                if dup:
                    conn.execute(
                        "INSERT OR IGNORE INTO discover_seen (source, source_id, title_id, status, query, created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (cand["source"], source_id, dup["id"], "seen", query["name"], now_iso()),
                    )
                    skipped += 1
                    continue

                title_id = _unique_title_id(conn, title, year)
                poster = ""
                if cand.get("poster_url"):
                    poster = await _download_poster(cand["poster_url"], title_id)
                conn.execute(
                    """INSERT INTO titles
                       (id, title, year, genre, rating, category, description, poster,
                        duration, seasons, added_at, cast_json, tags_json, awards_json,
                        stills_json, ai_summary, featured)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        title_id, title, year, cand.get("genre") or "", float(cand.get("rating") or 0),
                        cand.get("category") or "classic", cand.get("description") or "",
                        poster or (cand.get("poster_url") or ""),
                        cand.get("duration"), cand.get("seasons"), now_iso(),
                        json.dumps(cand.get("cast") or [], ensure_ascii=False),
                        json.dumps(cand.get("tags") or [], ensure_ascii=False),
                        "[]", "[]", None, 0,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO discover_seen (source, source_id, title_id, status, query, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (cand["source"], source_id, title_id, "added", query["name"], now_iso()),
                )
                # Коммит сразу: скачивание постера следующего кандидата занимает
                # секунды, и открытая транзакция держала бы блокировку записи,
                # из-за которой остальные запросы падали с "database is locked".
                conn.commit()
                added += 1
                new_ids.append(title_id)

            conn.commit()
            # Промежуточные счётчики: /api/discover/status показывает прогресс,
            # не дожидаясь конца прогона (он идёт минутами).
            conn.execute(
                "UPDATE discover_runs SET queries=?, found=?, added=?, skipped=? WHERE id=?",
                (len(queries), found, added, skipped, run_id),
            )
            conn.commit()
            await asyncio.sleep(0.4)  # вежливость к API между запросами

        # Обогащение новинок: описание, рейтинг, актёры, постер — как у старых.
        enriched = 0
        for title_id in new_ids:
            try:
                if await refresh_single(title_id, conn):
                    enriched += 1
            except Exception:
                continue

        conn.execute(
            "UPDATE discover_runs SET finished_at=?, queries=?, found=?, added=?, skipped=?, errors=? WHERE id=?",
            (now_iso(), len(queries), found, added, skipped, "; ".join(errors)[:1000], run_id),
        )
        conn.commit()
        conn.close()
        return {
            "run": run_id, "queries": len(queries), "found": found,
            "added": added, "skipped": skipped, "enriched": enriched,
            "page_offset": offset, "errors": errors,
        }


def _close_hanging_run(reason: str) -> None:
    """Закрыть прогон, который не дошёл до финального UPDATE (чтобы не висел fin=false)."""
    try:
        conn = open_db()
        conn.execute(
            "UPDATE discover_runs SET finished_at=?, errors=? WHERE finished_at = ''",
            (now_iso(), reason[:500]),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


async def _discover_background(limit: int | None) -> None:
    """Фоновый прогон с явным логом: ошибка задачи не должна теряться молча.

    «database is locked» — не повод терять ночь: рядом с наполнением пишут
    воркер заказов и обогащение каталога, поэтому прогон повторяется.
    """
    for attempt in (1, 2, 3):
        try:
            res = await run_discovery(max_new=limit)
            print(f"[discover] прогон #{res['run']}: найдено {res['found']}, "
                  f"добавлено {res['added']}, пропущено {res['skipped']}, ошибок {len(res['errors'])}")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 3:
                print(f"[discover] прогон упал: {type(exc).__name__}: {exc}")
                _close_hanging_run(f"locked: {exc}")
                return
            print(f"[discover] БД занята, повтор через 20 с (попытка {attempt}/3)")
            _close_hanging_run(f"locked: {exc}")
            await asyncio.sleep(20)
        except Exception as exc:
            print(f"[discover] прогон упал: {type(exc).__name__}: {exc}")
            return


async def _nightly_discovery() -> None:
    """Cron внутри процесса: раз в сутки в NNIR_DISCOVER_HOUR:00–:59.

    Минута выбирается случайно (как jitter у cron), чтобы несколько стендов
    не били по API одновременно. Время — локальное время контейнера.
    """
    while True:
        if DISCOVER_START_DELAY:
            # Проверка планировщика: не ждём 03:00, а запускаемся сразу.
            await asyncio.sleep(DISCOVER_START_DELAY)
            await _discover_background(None)
        now = datetime.now()
        target = now.replace(hour=DISCOVER_HOUR, minute=random.randint(0, 59), second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        delay = max(60, (target - now).total_seconds())
        print(f"[discover] следующий прогон: {target.isoformat(timespec='minutes')} (через {int(delay // 60)} мин)")
        await asyncio.sleep(delay)
        await _discover_background(None)


# --------------------------------------------------------------------------- #
#  Веб-копия видео (AC-3/DTS → AAC): такие дорожки браузеры не декодируют
# --------------------------------------------------------------------------- #

WEBCOPY_MAX_FILES = 8
_webcopy_locks: dict[str, asyncio.Lock] = {}


async def build_web_copies(order_id: str) -> dict:
    """Собрать браузерные копии всех видео заказа (фоном, после готовности).

    Видео копируется без перекодирования, звук — в AAC 2.0. Если звук уже AAC,
    файл пропускается: копия не нужна.
    """
    lock = _webcopy_locks.setdefault(order_id, asyncio.Lock())
    if lock.locked():
        return {"order": order_id, "skipped": "уже идёт"}
    async with lock:
        conn = open_db()
        try:
            row = conn.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                return {"error": "нет заказа"}
            files = json.loads(row["files_json"] or "[]")
            paths = [DLMOD.STREAMS_DIR / f["rel"] for f in files if f.get("rel")]
            if not paths and row["file_path"]:
                paths = [Path(row["file_path"])]
            paths = [
                p for p in paths
                if p.exists() and p.suffix.lower() in {".mp4", ".mkv", ".m4v", ".mov"}
            ][:WEBCOPY_MAX_FILES]

            built: list[str] = []
            skipped: list[str] = []
            probed: list[dict] = []
            for path in paths:
                info = await asyncio.to_thread(MEDIA.probe, path)
                probed.append({"file": path.name, **(info or {})})
                if not MEDIA.needs_web_copy(info):
                    skipped.append(path.name)
                    continue
                out = await asyncio.to_thread(MEDIA.make_web_copy, path)
                if out:
                    built.append(str(out))

            conn.execute(
                "UPDATE downloads SET web_path = ?, media_info = ? WHERE id = ?",
                (built[0] if built else (row["web_path"] or ""),
                 json.dumps(probed, ensure_ascii=False), order_id),
            )
            conn.commit()
            return {"order": order_id, "built": built, "skipped": skipped}
        finally:
            conn.close()


async def _sweep_web_copies() -> None:
    """На старте добрать копии для готовых заказов (не больше двух за запуск)."""
    await asyncio.sleep(15)
    conn = open_db()
    try:
        rows = conn.execute(
            "SELECT id FROM downloads WHERE status = ? AND (web_path = '' OR web_path IS NULL) LIMIT 2",
            (DLMOD.READY,),
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        try:
            res = await build_web_copies(row["id"])
            print(f"[media] {row['id']}: веб-копий собрано {len(res.get('built') or [])}")
        except Exception as exc:
            print(f"[media] {row['id']}: {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
#  Поиск по OMDB с кешем (поисковый запрос -> внешние тайтлы -> БД)
# --------------------------------------------------------------------------- #

SEARCH_CACHE_TTL_S = 25 * 60      # TTL кеша поиска: 25 минут
SEARCH_CACHE_MAX = 500            # при превышении чистим старые (половину)
OMDB_SEARCH_PAGE = 1              # одна страница результатов

# ---- Redis: горячий кеш ПЕРЕД БД (user search -> Redis -> SQLite -> OMDB) ----
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
_redis = None  # ленивый asyncio-клиент, если Redis доступен


def get_redis():
    """Ленивый клиент Redis (asyncio). None — Redis недоступен → цепочка идёт через SQLite."""
    global _redis
    if not REDIS_URL:
        return None
    if _redis is None:
        try:
            import redis.asyncio as aredis

            _redis = aredis.from_url(REDIS_URL, socket_connect_timeout=1.5, socket_timeout=1.5)
        except Exception:
            _redis = None
    return _redis


def _cache_key(query: str) -> str:
    return f"nnir:search:{query.strip().lower()}"


async def _redis_get(query: str) -> list[dict] | None:
    """Чтение из Redis. None — нет записи/Redis недоступен/битый JSON."""
    r = get_redis()
    if r is None:
        return None
    try:
        raw = await r.get(_cache_key(query))
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, list) else None
    except Exception:
        return None


async def _redis_set(query: str, titles: list[dict]) -> None:
    """Запись в Redis с TTL 25 минут. Ошибки Redis не роняют поиск."""
    r = get_redis()
    if r is None:
        return
    try:
        await r.set(_cache_key(query), json.dumps(titles, ensure_ascii=False), ex=SEARCH_CACHE_TTL_S)
    except Exception:
        pass


def _omdb_search_sync(query: str) -> list[dict]:
    """Поиск по OMDB (s=query). Возвращает список сырых результатов."""
    if not OMDB_KEY:
        return []
    url = OMDB_API + "?" + urllib.parse.urlencode({
        "s": query, "apikey": OMDB_KEY, "page": OMDB_SEARCH_PAGE,
    })
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("Response") == "True":
            return data.get("Search", [])
        return []
    except Exception:
        return []


# Русские прокатные названия → английские (для внешнего поиска по OMDB,
# который кириллицу не понимает). Ключ — как вводит пользователь.
_RU_TO_EN_SEARCH = {
    "во все тяжкие": "Breaking Bad",
    "тетрадь смерти": "Death Note",
    "атака титанов": "Attack on Titan",
    "врата штейна": "Steins;Gate",
    "стальной алхимик": "Fullmetal Alchemist",
    "игра престолов": "Game of Thrones",
    "шерлок": "Sherlock",
    "миллиарды": "Billions",
    "офис": "The Office",
    "клинок, рассекающий демонов": "Demon Slayer",
    "интерстеллар": "Interstellar",
    "начало": "Inception",
    "матрица": "The Matrix",
    "бриллиантовая рука": "The Diamond Arm",
    "джентльмены удачи": "Gentlemen of Fortune",
    "служебный роман": "Office Romance",
    "операция ы": "Operation Y",
    "иван васильевич": "Ivan Vasilievich Changes Profession",
}


async def omdb_search(query: str) -> list[dict]:
    """Поиск по OMDB без блокировки event loop. Кириллический запрос сначала
    ищется по словарю русских названий, затем — транслитом (OMDB понимает только
    латиницу), и только потом — как есть."""
    candidates = [query]
    has_cyrillic = any("\u0400" <= ch <= "\u04ff" for ch in query)
    if has_cyrillic:
        # 1) точное русское название из словаря
        exact = _RU_TO_EN_SEARCH.get(query.strip().lower())
        if exact:
            candidates.insert(0, exact)
        # 2) транслитерация
        translit = translit_ru_to_lat(query)
        if translit.strip() and translit != query:
            candidates.append(translit.strip())

    seen: set[str] = set()
    results: list[dict] = []
    for cand in candidates:
        if not cand:
            continue
        batch = await asyncio.to_thread(_omdb_search_sync, cand)
        for r in batch:
            imdb = r.get("imdbID", "")
            if imdb and imdb not in seen:
                seen.add(imdb)
                results.append(r)
        if results and cand != query:
            break  # нашли по словарю/транслиту — не дублируем живой запрос
    return results


def external_to_title(omdb: dict, poster_local: str) -> dict:
    """Сырой результат OMDB (поиск или полные данные) → модель Title фронта.
    Если есть полные данные (plot=full) — рейтинг и описание попадают в карточку."""
    # год из "2008–2013" -> 2008
    year = 0
    m = re.match(r"(\d{4})", (omdb.get("Year") or ""))
    if m:
        year = int(m.group(1))
    rating = 0.0
    try:
        rating = round(float(omdb.get("imdbRating", 0) or 0), 1)
    except (ValueError, TypeError):
        pass
    plot = omdb.get("Plot", "")
    if plot in ("N/A", "N/A"):
        plot = ""
    return {
        "id": omdb.get("imdbID", ""),
        "title": omdb.get("Title", "Без названия"),
        "year": year,
        "genre": omdb.get("Genre", omdb.get("Type", "movie")).split(",")[0].strip(),
        "rating": rating,
        "category": "series" if omdb.get("Type") == "series" else "classic",
        "description": plot,
        "poster": poster_local or omdb.get("Poster", ""),
        "likes": 0,
        "addedAt": now_iso(),
        "cast": [a.strip() for a in (omdb.get("Actors", "") or "").split(",") if a.strip()][:6],
        "tags": [],
        "awards": [],
        "stills": [],
        "external": True,                   # пометка: тайтл из внешнего поиска
        "externalQuery": "",
    }


async def search_omdb_with_cache(conn: sqlite3.Connection, query: str) -> list[dict]:
    """Цепочка поиска по OMDB с двумя уровнями кеша:
       1. Redis  — горячий кеш (TTL 25 мин, LRU-эвикция при переполнении);
       2. SQLite — search_cache (TTL 25 мин, при превышении лимита — половина);
       3. OMDB   — живой запрос, результат сохраняется в БД И в Redis.
    Redis недоступен — цепочка автоматически идёт через SQLite + OMDB."""
    norm_q = query.strip().lower()

    # 1. Redis: мгновенный ответ, API и БД-запрос не нужны.
    from_redis = await _redis_get(norm_q)
    if from_redis is not None:
        return from_redis

    # 2. SQLite: кеш предыдущих поисков.
    now = datetime.now(timezone.utc)
    row = conn.execute("SELECT results_json, created_at FROM search_cache WHERE query = ?", (norm_q,)).fetchone()
    if row:
        try:
            created = datetime.fromisoformat(row["created_at"])
            if (now - created).total_seconds() < SEARCH_CACHE_TTL_S:
                titles = json.loads(row["results_json"])
                # подогреваем Redis из БД — следующий запрос возьмёт кеш оттуда
                await _redis_set(norm_q, titles)
                return titles
        except (ValueError, json.JSONDecodeError):
            pass  # битый кеш — переспрашиваем

    # 3. OMDB: живой запрос + сохранение в БД и Redis.
    raw = await omdb_search(norm_q)
    titles: list[dict] = []
    for r in raw:
        imdb = r.get("imdbID", "")
        if not imdb:
            continue
        # Полные данные (описание, рейтинг) — при первом поиске; постер — локально.
        full = await omdb_title_by_id(imdb)
        poster = ""
        if full and full.get("Poster") and full["Poster"] != "N/A":
            poster = await _download_poster(full["Poster"], imdb)
        titles.append(external_to_title(full or r, poster))
        conn.execute(
            "INSERT OR REPLACE INTO external_titles (imdb_id, omdb_json, poster_local, fetched_at, source_query) VALUES (?,?,?,?,?)",
            (imdb, json.dumps(full or r, ensure_ascii=False), poster, now_iso(), norm_q[:80]),
        )
    conn.execute(
        "INSERT OR REPLACE INTO search_cache (query, results_json, created_at) VALUES (?,?,?)",
        (norm_q, json.dumps(titles, ensure_ascii=False), now_iso()),
    )
    _prune_search_cache(conn)
    conn.commit()
    await _redis_set(norm_q, titles)  # горячий слой для повторных запросов
    return titles


async def omdb_title_by_id(imdb_id: str) -> dict | None:
    """Полные данные тайтла по IMDb id (i=<id>), без блокировки event loop."""
    if not OMDB_KEY or not imdb_id:
        return None
    url = OMDB_API + "?" + urllib.parse.urlencode({"i": imdb_id, "plot": "full", "apikey": OMDB_KEY})
    try:
        return await asyncio.to_thread(_omdb_title_by_id_sync, url)
    except Exception:
        return None


def _omdb_title_by_id_sync(url: str) -> dict | None:
    """Синхронный GET полного тайтла по id (в thread executor)."""
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("Response") == "True" else None
    except Exception:
        return None


def _prune_search_cache(conn: sqlite3.Connection) -> None:
    """Чистка кеша поиска: удаляем записи СТАРШЕ TTL (25 мин); если записей
    больше SEARCH_CACHE_MAX — оставляем свежайшую половину (эвикция, как в Redis)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SEARCH_CACHE_TTL_S)).isoformat()
    conn.execute("DELETE FROM search_cache WHERE created_at < ?", (cutoff,))
    count = conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
    if count > SEARCH_CACHE_MAX:
        # удаляем половину самых старых
        conn.execute(
            """DELETE FROM search_cache WHERE query IN (
                  SELECT query FROM search_cache ORDER BY created_at ASC LIMIT ?
              )""",
            (count - SEARCH_CACHE_MAX // 2,),
        )


# --------------------------------------------------------------------------- #
#  Shikimori — аниме-источник (русские названия/описания, в отличие от OMDB)
# --------------------------------------------------------------------------- #
# OMDB по аниме слаб: нет русских названий, описания скудные, постеры часто
# отсутствуют. Shikimori (shikimori.one) — русскоязычная база аниме: русские
# названия, описания, жанры, оценки, постеры, сезоны. Ищем так же с кешем:
# Redis -> SQLite (search_cache с префиксом "shiki:") -> живой API.

SHIKI_CACHE_TTL_S = 6 * 3600      # аниме-данные живут дольше: 6 часов
SHIKI_CACHE_MAX = 400


def _prune_shiki_cache(conn: sqlite3.Connection) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=SHIKI_CACHE_TTL_S)).isoformat()
    conn.execute("DELETE FROM search_cache WHERE query LIKE 'shiki:%' AND created_at < ?", (cutoff,))
    count = conn.execute("SELECT COUNT(*) FROM search_cache WHERE query LIKE 'shiki:%'").fetchone()[0]
    if count > SHIKI_CACHE_MAX:
        conn.execute(
            """DELETE FROM search_cache WHERE query IN (
                  SELECT query FROM search_cache WHERE query LIKE 'shiki:%'
                  ORDER BY created_at ASC LIMIT ?
              )""",
            (count - SHIKI_CACHE_MAX // 2,),
        )


async def search_shikimori_with_cache(conn: sqlite3.Connection, query: str) -> list[dict]:
    """Поиск аниме по Shikimori с кешем (Redis -> SQLite -> API), как OMDB-цепочка.
    Результаты — в формате Title (external_to_title), id = 'shi<id>'."""
    norm_q = query.strip().lower()
    cache_key = f"shiki:{norm_q}"

    from_redis = await _redis_get(cache_key)
    if from_redis is not None:
        return from_redis

    now = datetime.now(timezone.utc)
    row = conn.execute("SELECT results_json, created_at FROM search_cache WHERE query = ?", (cache_key,)).fetchone()
    if row:
        try:
            created = datetime.fromisoformat(row["created_at"])
            if (now - created).total_seconds() < SHIKI_CACHE_TTL_S:
                titles = json.loads(row["results_json"])
                await _redis_set(cache_key, titles)
                return titles
        except (ValueError, json.JSONDecodeError):
            pass

    # Живой запрос: ищем русское/английское название в Shikimori.
    raw = await asyncio.to_thread(SHIKI.search_sync, query)
    titles: list[dict] = []
    if raw:
        # Полные данные (описание, жанры) и постеры качаем ПАРАЛЛЕЛЬНО —
        # иначе первый поиск аниме висит по 20+ секунд (12 тайтлов × 2 запроса).
        # Семафор 3: Shikimori вежлив к 5 rps, 24 запроса разом дадут 429.
        _gate = asyncio.Semaphore(3)

        async def enrich(anime: dict) -> tuple[dict, str] | None:
            sid = anime.get("id")
            if not sid:
                return None
            try:
                async with _gate:
                    full = await asyncio.to_thread(SHIKI.title_sync, int(sid)) or anime
            except (TypeError, ValueError):
                full = anime
            poster = ""
            poster_url = SHIKI._poster_url(full)
            if poster_url.startswith("http"):
                async with _gate:
                    poster = await _download_poster(poster_url, f"shi{sid}")
            return full, poster

        enriched = await asyncio.gather(*(enrich(a) for a in raw))
        for anime, (full, poster) in zip(raw, enriched):
            if full is None:
                continue
            sid = anime.get("id")
            titles.append(SHIKI.to_title(full, poster))
            conn.execute(
                "INSERT OR REPLACE INTO external_titles (imdb_id, omdb_json, poster_local, fetched_at, source_query) VALUES (?,?,?,?,?)",
                (f"shi{sid}", json.dumps(full, ensure_ascii=False), poster, now_iso(), query[:80]),
            )
    conn.execute(
        "INSERT OR REPLACE INTO search_cache (query, results_json, created_at) VALUES (?,?,?)",
        (cache_key, json.dumps(titles, ensure_ascii=False), now_iso()),
    )
    _prune_shiki_cache(conn)
    conn.commit()
    await _redis_set(cache_key, titles)
    return titles


def get_external_title(conn: sqlite3.Connection, imdb_id: str) -> dict | None:
    """Детальная внешнего тайтла: из external_titles (постер локально).
    shi<id> — аниме из Shikimori (своя конвертация), tt… — OMDB/IMDb."""
    row = conn.execute(
        "SELECT omdb_json, poster_local FROM external_titles WHERE imdb_id = ?", (imdb_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        omdb = json.loads(row["omdb_json"])
    except json.JSONDecodeError:
        return None
    if imdb_id.startswith("shi"):
        return SHIKI.to_title(omdb, row["poster_local"] or "")
    return external_to_title(omdb, row["poster_local"] or "")


# --------------------------------------------------------------------------- #
#  «Пользователю это интересно»: подбор похожих тайтлов (фоновый + кеш)
# --------------------------------------------------------------------------- #
# Когда пользователь открывает тайтл, сервер в фоне подбирает похожие:
#   - локальные — из каталога (та же категория/теги/жанр, без текущего);
#   - внешние  — OMDB-поиск по названию тайтла (сиквелы, спин-оффы,
#     ремейки, «семейство»), кешируется в search_cache/Redis как при обычном поиске.
# Эндпоинт /api/titles/{id}/similar. Первый запрос ходит в API (~секунды),
# повторные — мгновенно из Redis/БД. Подогрев запускается лениво при
# открытии детальной, чтобы похожие были готовы к моменту просмотра.

SIMILAR_CACHE_TTL_S = 6 * 3600    # похожие живут дольше: 6 часов

_similar_tasks: dict[str, asyncio.Task] = {}  # одна активная задача подогрева на тайтл


async def _prewarm_similar(title_id: str) -> None:
    """Фоновый подогрев похожих: поиск в OMDB по названию тайтла -> кеш.
    Локальные похожие доступны сразу; эта задача делает внешние готовыми
    к моменту второго обращения к детальной (обычно за ~2-5 секунд).
    Для аниме OMDB часто пуст (русское название) — добираем Shikimori."""
    conn = open_db()
    try:
        row = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
        if row is None:
            return
        current = title_row_to_dict(row, conn)
        if current.get("title"):
            q = current["title"][:60]
            ext = await search_omdb_with_cache(conn, q)
            if not ext and q.strip():
                await search_shikimori_with_cache(conn, q)
    except sqlite3.Error:
        # Фоновая задача: блокировка БД или сбой записи не должны всплывать
        # необработанным исключением в логах. Похожие просто догрузятся позже.
        pass
    finally:
        conn.close()


def trigger_similar_lazy(title_id: str) -> None:
    """Ленивый запуск подогрева похожих из GET /api/titles/{id}: один на тайтл,
    не ждём и не блокируем ответ детальной."""
    loop = _main_loop
    if loop is None or loop.is_closed():
        return
    task = _similar_tasks.get(title_id)
    if task is not None and not task.done():
        return  # уже греется
    try:
        _similar_tasks[title_id] = loop.create_task(_prewarm_similar(title_id))
    except RuntimeError:
        pass


async def find_similar(conn: sqlite3.Connection, title_id: str) -> list[dict]:
    """Похожие тайтлы для детальной: локальные каталога + внешние OMDB."""
    row = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    current = title_row_to_dict(row, conn)

    # 1. Локальные похожие: та же категория, близкие теги, без текущего.
    local = []
    if current:
        local = [
            t for t in [title_row_to_dict(r, conn) for r in conn.execute("SELECT * FROM titles").fetchall()]
            if t["id"] != title_id
            and t["category"] == current["category"]
            and (set(t.get("tags", [])) & set(current.get("tags", [])) or t.get("genre") == current.get("genre"))
        ][:5]

    # 2. Внешние похожие из OMDB — только уже закешированные (подогрев после
    #    открытия детальной гоняется фоном; первый ответ мгновенен локальными).
    external = []
    if OMDB_KEY and current.get("title"):
        q = current["title"][:60].strip().lower()
        row = conn.execute("SELECT results_json, created_at FROM search_cache WHERE query = ?", (q,)).fetchone()
        if row:
            try:
                created = datetime.fromisoformat(row["created_at"])
                if (datetime.now(timezone.utc) - created).total_seconds() < SEARCH_CACHE_TTL_S:
                    cached = json.loads(row["results_json"])
                    external = [t for t in cached if t["id"] != title_id][:6]
            except (ValueError, json.JSONDecodeError):
                pass

    # 3. Складываем: локальные впереди (они точно открываются с детальной),
    #    внешние добавляем только если ещё не набрали 6 и они не дублируются.
    seen = {t["id"] for t in local}
    for t in external:
        if t["id"] not in seen:
            local.append(t)
            seen.add(t["id"])
        if len(local) >= 8:
            break
    return local[:8]


def hash_password(password: str) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000)
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, digest = stored.split("$", 1)
    except ValueError:
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000)
    return hmac.compare_digest(calc.hex(), digest)


def row_to_user(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "name": row["name"], "email": row["email"],
            "avatarColor": row["avatar_color"], "isAdmin": bool(row["is_admin"])}


def auth_required(authorization: str | None = Header(default=None),
                  nnir_token: str | None = Cookie(default=None),
                  conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    token = _token_from(authorization, nnir_token)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется авторизация (Bearer-токен или cookie сессии).")
    row = conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ?", (token,)
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный или истёкший токен.")
    return row


def stream_auth(token: str | None = Query(default=None),
                nnir_token: str | None = Cookie(default=None),
                conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    """Авторизация для <video src> (нельзя приложить Bearer-заголовок к тегу):
    токен передаётся query-параметром ?token=… или приходит cookie сессии —
    проверяется так же, как Bearer."""
    lookup = (token or "").strip() or (nnir_token or "").strip()
    if not lookup:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется авторизация (?token=… или cookie).")
    row = conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ?", (lookup,)
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный или истёкший токен.")
    return row


def abs_asset(url: str | None) -> str:
    """Путь картинки → абсолютный от корня.

    В каталоге часть постеров записана без ведущего слэша ('img/kuhnya.jpg').
    На главной браузер такой путь ещё разрешает от корня, а на вложенном
    маршруте (/title/kuhnya, /genre/…) — относительно него, получается
    /title/img/kuhnya.jpg и битая картинка. Поэтому наружу всегда отдаём '/img/…'.
    """
    p = (url or "").strip()
    if p and not p.startswith(("/", "http://", "https://", "data:")):
        return "/" + p
    return p


def title_row_to_dict(row: sqlite3.Row, conn: sqlite3.Connection, user_id: str | None = None) -> dict:
    """Строка titles → модель Title фронта + счётчик лайков из favorites."""
    likes = conn.execute("SELECT COUNT(*) FROM favorites WHERE title_id = ?", (row["id"],)).fetchone()[0]

    def loads(v, default):
        try:
            return json.loads(v) if v else default
        except json.JSONDecodeError:
            return default

    d = {
        "id": row["id"],
        "title": row["title"],
        "year": row["year"],
        "genre": row["genre"],
        "rating": row["rating"],
        "category": row["category"],
        "description": row["description"],
        "poster": abs_asset(row["poster"]),
        "likes": likes,
        "addedAt": row["added_at"],
        "cast": loads(row["cast_json"], []),
        "tags": loads(row["tags_json"], []),
        "awards": loads(row["awards_json"], []),
        # Кадры тоже лежат путями вида 'img/stills/…' — на вложенном маршруте
        # без ведущего слэша они превращаются в 404.
        "stills": [abs_asset(s) for s in loads(row["stills_json"], [])],
        "aiSummary": row["ai_summary"],
        "featured": bool(row["featured"]),
    }
    if row["duration"] is not None:
        d["duration"] = row["duration"]
    if row["seasons"] is not None:
        d["seasons"] = row["seasons"]
    return d


# --------------------------------------------------------------------------- #
#  Бизнес-модели (Pydantic)
# --------------------------------------------------------------------------- #

class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)


class VerifyIn(BaseModel):
    code: str = Field(min_length=6, max_length=10)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class WatchIn(BaseModel):
    titleId: str
    progress: int = Field(ge=0, le=100, default=0)
    # Плеер: серия и момент просмотра (секунды), для точного «продолжить».
    episode: int = Field(ge=1, default=1)
    position: int = Field(ge=0, default=0)
    duration: int = Field(ge=0, default=0)


# Простой реестр кодов подтверждения: email -> {code, expires_at} (в памяти).
# На ПР4: письмо на почту или запись в БД. Сейчас — только для демо-демонстрации:
# код возвращается в ответе, чтобы можно было пройти регистрацию.
REG_CODE_TTL_S = 600
reg_codes: dict[str, dict] = {}


# --------------------------------------------------------------------------- #
#  Приложение
# --------------------------------------------------------------------------- #

app = FastAPI(title="NNIR API", version="3.0.0", description="Каталог фильмов/сериалов — сервер (ПР3)")

# Прокси nginx работает на одном хосте, но CORS оставляем для прямого доступа к API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Постеры, скачанные из OMDB, раздаём как статику (/posters/<id>.jpg).
app.mount("/posters", StaticFiles(directory=POSTERS_DIR), name="posters")


def _ensure_admin() -> None:
    """Назначаем админа: юзер из NNIR_ADMIN_EMAIL (если задан), иначе первый.
    В учебном демо это делает панель доступной без ручной правки БД."""
    conn = open_db()
    try:
        email = (_env.get("NNIR_ADMIN_EMAIL") or "").strip().lower()
        if email:
            conn.execute(
                "UPDATE users SET is_admin = 1 WHERE lower(email) = ?", (email,)
            )
        else:
            # нет env — первый зарегистрированный становится админом.
            conn.execute(
                "UPDATE users SET is_admin = 1 "
                "WHERE id = (SELECT id FROM users ORDER BY created_at LIMIT 1)"
            )
        conn.commit()
        cnt = conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0]
        print(f"[admin] админов: {cnt} (env NNIR_ADMIN_EMAIL или первый юзер)")
    finally:
        conn.close()


@app.on_event("startup")
def startup() -> None:
    init_db()
    inserted = seed_titles()
    if inserted:
        print(f"[seed] Каталог заполнен: {inserted} тайтлов из catalog.json")

    # Админ: помечаем юзера из NNIR_ADMIN_EMAIL (если задан), иначе — первого.
    _ensure_admin()

    # Торрент-движок: постоянный aria2-демон (JSON-RPC, только localhost) + воркер очереди.
    DLMOD.STREAMS_DIR.mkdir(parents=True, exist_ok=True)
    # DNS-блокировка трекеров: системный резолвер контейнера режет rutor/трекеры,
    # прямой UDP 53 к 8.8.8.8/1.1.1.1 работает. Прописываем резолвер в контейнер,
    # чтобы aria2 мог резолвить трекеры magnet-ссылок.
    try:
        Path("/etc/resolv.conf").write_text(
            "nameserver 8.8.8.8\nnameserver 1.1.1.1\n", encoding="utf-8"
        )
        print("[torrent] DNS-резолвер контейнера переключён на 8.8.8.8/1.1.1.1")
    except Exception as e:
        print(f"[torrent] не удалось переключить DNS: {e}")
    try:
        subprocess.Popen(
            ["aria2c", "--enable-rpc", "--rpc-listen-all=false", "--rpc-listen-port=6801",
             "--rpc-secret=nnir", "--console-log-level=warn", "--seed-time=0",
             "--max-concurrent-downloads=1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        output_dir_env = _env.get("NNIR_STREAMS")
        if output_dir_env:
            DLMOD.STREAMS_DIR = Path(output_dir_env)
        print("[torrent] aria2 RPC запущен; воркер очереди активен")
    except FileNotFoundError:
        print("[torrent] aria2 НЕ установлен — «Заказать» будет уходить в error")

    # Крон: обогащение каталога и ночное авто-наполнение.
    global _main_loop
    _main_loop = asyncio.get_event_loop()
    if OMDB_KEY or TMDB.available():
        _main_loop.create_task(_periodic_omdb_refresh())
        _main_loop.create_task(_refresh_all_guarded())
    if DISCOVER_ENABLED:
        _main_loop.create_task(_nightly_discovery())
    # Веб-копия видео: после готовности заказа и для тех, что уже скачаны.
    DLMOD.ON_READY.append(lambda oid: _main_loop.create_task(build_web_copies(oid)))
    _main_loop.create_task(_sweep_web_copies())
    if OMDB_KEY:
        # Воркер очереди заказов (по-одному, честный прогресс через RPC).
        _main_loop.create_task(DLMOD.DownloadWorker(DB_PATH, _main_loop)._run())
        print("[omdb] ключ задан — каталог обогащается с OMDB API")
    else:
        print("[omdb] ключ OMDB не задан (NNIR_OMDB_KEY) — данные каталога без обогащения")


# ------------------------------ Каталог ----------------------------------- #

@app.get("/api/health")
def health():
    return {"status": "ok", "service": "nnir", "time": now_iso(), "redis": "configured" if REDIS_URL else "off"}


@app.get("/api/titles")
def list_titles(conn: sqlite3.Connection = Depends(get_db)):
    # Ленивое обогащение: если есть тайтлы без свежих OMDB-данных —
    # запускаем фоновое обновление и сразу отдаём текущее состояние.
    trigger_lazy_refresh()
    rows = conn.execute("SELECT * FROM titles ORDER BY title COLLATE NOCASE").fetchall()
    return [title_row_to_dict(r, conn) for r in rows]


# ------------------------------- Жанры ------------------------------------ #
# Жанр в БД — строка (может быть списком через запятую), поэтому группировку
# делаем разбором на токены. Источник — только таблица titles, т.е. то, что
# реально лежит в БД; новые тайтлы попадают в ленты жанров автоматически.

_GENRE_SPLIT = re.compile(r"[,;/|]+")


def split_genres(raw: Any) -> list[str]:
    """'драма, триллер' → ['драма', 'триллер'] (без пустых и дублей)."""
    out: list[str] = []
    seen: set[str] = set()
    for part in _GENRE_SPLIT.split(str(raw or "")):
        g = part.strip()
        key = g.lower()
        if g and key not in seen:
            seen.add(key)
            out.append(g)
    return out


@app.get("/api/genres")
def list_genres(conn: sqlite3.Connection = Depends(get_db)):
    """Жанры из БД с количеством тайтлов: [{genre, count}], по убыванию count."""
    counts: dict[str, int] = {}
    spellings: dict[str, str] = {}
    for row in conn.execute("SELECT genre FROM titles").fetchall():
        for g in split_genres(row["genre"]):
            key = g.lower()
            spellings.setdefault(key, g)
            counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts, key=lambda k: (-counts[k], k))
    return [{"genre": spellings[k], "count": counts[k]} for k in ordered]


@app.get("/api/genres/{genre}")
def titles_by_genre(
    genre: str,
    sort: str = Query("popular", pattern="^(popular|rating|year|title)$"),
    limit: int = Query(500, ge=1, le=1000),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Все тайтлы одного жанра — страница «Смотреть все» на фронте."""
    wanted = urllib.parse.unquote(genre).strip().lower()
    items = [
        title_row_to_dict(r, conn)
        for r in conn.execute("SELECT * FROM titles").fetchall()
        if wanted in {g.lower() for g in split_genres(r["genre"])}
    ]
    if sort == "rating":
        items.sort(key=lambda t: t["rating"], reverse=True)
    elif sort == "year":
        items.sort(key=lambda t: t["year"], reverse=True)
    elif sort == "title":
        items.sort(key=lambda t: t["title"].lower())
    else:
        items.sort(key=lambda t: (t.get("likes") or 0, t["rating"], t["year"]), reverse=True)
    return {"genre": genre, "total": len(items), "sort": sort, "items": items[:limit]}


@app.post("/api/omdb/refresh")
async def omdb_refresh():
    """Ручной запуск обогащения каталога из OMDB (фоново — не блокируем ответ)."""
    loop = asyncio.get_running_loop()
    loop.create_task(_refresh_all_guarded())
    return {"started": True, "note": "обогащение идёт в фоне — статус в omdb_cache"}


def _external_title_models(conn: sqlite3.Connection) -> list[dict]:
    """Все внешние тайтлы (OMDB + Shikimori) в виде моделей Title — для включения
    в корпус нечёткого поиска. Чтобы «безработнный» совпал с уже кешированным
    «Реинкарнация безработного», а не уходил пустым в живую внешнюю сеть."""
    models: list[dict] = []
    for row in conn.execute("SELECT imdb_id, omdb_json, poster_local FROM external_titles").fetchall():
        try:
            omdb = json.loads(row["omdb_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if row["imdb_id"].startswith("shi"):
            models.append(SHIKI.to_title(omdb, row["poster_local"] or ""))
        else:
            models.append(external_to_title(omdb, row["poster_local"] or ""))
    return models


@app.get("/api/search")
async def search(q: str = "", conn: sqlite3.Connection = Depends(get_db)):
    """Полноценный поиск: морфология (рус/англ), транслитерация, синонимы,
    опечатки + все текстовые поля каталога и уже найденных внешних тайтлов.
    Если «своё» ничего не нашло — запрос уходит в OMDB и Shikimori (с кешем),
    результаты сохраняются в БД (external_titles). Без q возвращает каталог."""
    rows = conn.execute("SELECT * FROM titles").fetchall()
    titles = [title_row_to_dict(r, conn) for r in rows]
    # Внешние (OMDB/Shikimori) тайтлы, что уже были найдены ранее, тоже участвуют
    # в поиске — это даёт совпадение по опечаткам и русским названиям без сети.
    local = search_titles(titles + _external_title_models(conn), q)

    q0 = q.strip()
    # Внешний поиск (OMDB + Shikimori) — только если «своё» не дало результатов.
    if q0 and OMDB_KEY and not local:
        searched: list[str] = []
        # Пробуем исходный запрос и, если это опечатка (двойные буквы),
        # его исправленные варианты — внешние базы тоже не понимают опечатки.
        queries = [q0[:100]] + [c[:100] for c in _correct_typos(q0) if c not in searched]
        seen_ids: set[str] = set()
        for attempt in queries:
            if attempt in searched:
                continue
            searched.append(attempt)
            external = await search_omdb_with_cache(conn, attempt)
            for t in external:
                if t["id"] not in seen_ids:
                    seen_ids.add(t["id"])
                    local.append(t)
            if not external:
                shiki = await search_shikimori_with_cache(conn, attempt)
                for t in shiki:
                    if t["id"] not in seen_ids:
                        seen_ids.add(t["id"])
                        local.append(t)
            if seen_ids:
                break  # нашли — исправленных вариантов больше не нужно
    return local


@app.get("/api/titles/{title_id}")
def get_title(title_id: str, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
    if row is None:
        # Внешний тайтл из OMDB-поиска (кеширован в external_titles).
        ext = get_external_title(conn, title_id)
        if ext is not None:
            return ext
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    # Сервер в фоне видит интерес пользователя: запускаем подогрев похожих
    # (локальные отдаются сразу, внешние OMDB — догрузятся через секунды).
    trigger_similar_lazy(title_id)
    return title_row_to_dict(row, conn)


@app.get("/api/titles/{title_id}/similar")
async def similar(title_id: str, conn: sqlite3.Connection = Depends(get_db)):
    """Похожие тайтлы: локальные каталога (мгновенно) + внешние OMDB.
    Первый запрос сам запускает фоновый подогрев (OMDB + постеры); детальная
    переспрашивает через пару секунд и получает полный набор — мгновенно."""
    trigger_similar_lazy(title_id)  # греем фоном, не блокируя этот ответ
    return await find_similar(conn, title_id)


# --------------------------- Поиск по трекерам ------------------------------ #
# «Где скачать»: внешние торрент-трекеры (rutor, TPB, nyaa, EZTV) через адаптеры
# в trackers.py. Двухуровневый кеш как у OMDB-поиска: Redis (горячий, TTL 20 мин)
# -> SQLite torrent_cache -> живой опрос трекеров (результат сохраняется в оба).

TORRENT_CACHE_TTL_S = 20 * 60


def _torrent_cache_key(query: str) -> str:
    return f"nnir:torrents:{query.strip().lower()}"


def _title_imdb_id(conn: sqlite3.Connection, title_id: str | None) -> str:
    """IMDb-идентификатор тайтла каталога из omdb_cache (для EZTV API)."""
    if not title_id:
        return ""
    row = conn.execute(
        "SELECT omdb_json FROM omdb_cache WHERE title_id = ?", (title_id,)
    ).fetchone()
    if not row:
        return ""
    try:
        return str(json.loads(row["omdb_json"]).get("imdbID", ""))
    except json.JSONDecodeError:
        return ""


def tracker_query_for_title(conn: sqlite3.Connection, title_id: str, title: str = "") -> tuple[str, bool]:
    """Какой запрос слать трекерам для тайтла (+флаг anime).
    Для каталога — его название; для внешнего shi<id> (Shikimori) — латинское
    имя франшизы без «Season N» (nyaa/rutor ищут «Mushoku Tensei», а не русское
    «Реинкарнация безработного» и не полное «Jobless Reincarnation Season 3»)."""
    if not title_id.startswith("shi"):
        return (title or "").strip(), False
    ext = get_external_title(conn, title_id)
    if ext is None:
        return (title or "").strip(), True
    q = ext.get("english") or ""
    if isinstance(q, list):
        q = " ".join(q) if len(q) > 1 else (q[0] if q else "")
    if not q.strip():
        q = ext.get("title") or ""
    base = re.split(r"[:—«(]", q)[0].strip()
    base = re.sub(r"\s*(?:-?\s*[sS]eason\s*\d+|-\s*[sS]\d+)", "", base).strip()
    return (base if len(base) >= 4 else q), True


def _torrent_season(name: str) -> set[int] | None:
    """Какие сезоны заявляет раздача по имени. None — не указано (может быть
    любой бокс без маркировки). Варианты написания, встречающиеся на rutor/nyaa:
    S01, S01-05, [S01], Season 2, Season 2 Part 2, «Сезон 1», «1 сезон»,
    римские «I/II/III» (Mushoku Tensei III), «S2P1», «S3E12». Возвращает
    множество номеров сезонов (для диапазона S01-05 — {1..5})."""
    if not name:
        return None
    s = re.sub(r"\(.*?\)", "", name)  # годы в скобках не мешают
    seasons: set[int] = set()
    # S01 / S01-05 / S2P1 / S3E12 / [S01]
    for m in re.finditer(r"(?i)\bS(\d{1,2})(?:-S?(\d{1,2}))?(?:[EРP](\d{1,3}))?\b", s):
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        seasons.update(range(min(a, b), max(a, b) + 1))
    # Season N / Season N Part N
    for m in re.finditer(r"(?i)\bSeason\s+(\d{1,2})(?:\s*,?\s*(\d{1,2}))?\b", s):
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        seasons.update(range(min(a, b), max(a, b) + 1))
    # «Сезон N», «N сезон(а/ов)»
    for m in re.finditer(r"(?i)(?:Сезон|Season)\s+(\d{1,2})", s):
        seasons.add(int(m.group(1)))
    for m in re.finditer(r"(?i)\b(\d{1,2})\s+сезон", s):
        seasons.add(int(m.group(1)))
    # Римские номера (Mushoku Tensei III, «Часть IV») — только когда рядом нет
    # арабских (иначе «Сезон 1 (2019)» ложных римских не ловим).
    if not seasons:
        roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
                 "VIII": 8, "IX": 9, "X": 10}
        for word in re.findall(r"\b[IVX]{1,5}\b", s.upper()):
            if word in roman:
                seasons.add(roman[word])
    return seasons or None


_ROMAN_NUM = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
              "VIII": 8, "IX": 9, "X": 10}


def _title_season(ext_title: dict | None) -> int | None:
    """Сезон тайтла из Shikimori-имени (external title). «Season 2 Part 2» → 2,
    «Mushoku Tensei III» → 3; без маркера (первый сезон) → 1."""
    if not ext_title:
        return None
    en = ext_title.get("english") or ""
    if isinstance(en, list):
        en = " ".join(en)
    text = f"{en} {ext_title.get('name') or ''}"
    if not text.strip():
        return None
    m = re.search(r"(?i)\bSeason\s+(\d{1,2})", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\b([IVX]{1,5})\b", text.upper())
    if m and m.group(1) in _ROMAN_NUM:
        return _ROMAN_NUM[m.group(1)]
    # «Season 2» нет, римских нет — вероятно первый сезон (Shikimori его не маркирует).
    if "Season" in text or re.search(r"\bS\d", text, re.I):
        return None
    return 1


def _title_season_raw(conn: sqlite3.Connection, title_id: str) -> int | None:
    """Сезон внешнего тайтла из СЫРОГО Shikimori-json (english/name — их нет
    в model Title после to_title, поэтому читаем external_titles напрямую)."""
    if not title_id.startswith("shi"):
        return None
    row = conn.execute(
        "SELECT omdb_json FROM external_titles WHERE imdb_id = ?", (title_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        raw = json.loads(row["omdb_json"])
    except (json.JSONDecodeError, TypeError):
        return None
    return _title_season(raw)


def _rank_torrents(items: list[dict], want_season: int | None) -> list[dict]:
    """Сортировка раздач по сезону тайтла: подходящие (и без указания сезона)
    выше, чужие сезоны ниже. Дополняет каждую раздачу сезоном-меткой seasonLabel."""
    def season_key(t: dict) -> tuple:
        st = _torrent_season(t.get("title") or "")
        if want_season is None:
            return (0, -(t.get("seeds") or 0))          # сезон тайтла неизвестен — по сидам
        if st is None:
            return (2, -(t.get("seeds") or 0))          # без сезона — может содержать любой
        if want_season in st:
            return (0, -(t.get("seeds") or 0))          # сам тайтл-сезон — вперёд
        return (3, -(t.get("seeds") or 0))              # чужой сезон — вниз
    ranked = sorted(items, key=season_key)
    # Подпись сезона для UI (пользователь видит, что выбирает).
    for t in ranked:
        st = _torrent_season(t.get("title") or "")
        if st and not t.get("seasonLabel"):
            t["seasonLabel"] = ", ".join(f"S{x:02d}" for x in sorted(st))
    # Чужие сезоны не скрываем полностью — просто уходят вниз; там могут быть
    # комплекты с перепутанной маркировкой, пользователь сам решит.
    return ranked


def _torrents_cached(conn: sqlite3.Connection, query: str, anime: bool,
                     imdb_id: str = "") -> list[dict]:
    """Раздачи из SQLite-кеша (торрентный кеш 20 мин). Пусто — живого нет,
    но вызывающий (async) добьёт из трекеров. Единый читатель для торрентов
    и заказа: чтобы несколько кликов «Заказать» не гоняли сеть параллельно
    и не дрались за write-lock БД (было database is locked)."""
    norm_q = query.strip().lower()
    if not norm_q:
        return []
    now = datetime.now(timezone.utc)
    row = conn.execute(
        "SELECT results_json, created_at FROM torrent_cache WHERE query = ?", (norm_q,)
    ).fetchone()
    if not row:
        return []
    try:
        created = datetime.fromisoformat(row["created_at"])
        if (now - created).total_seconds() < TORRENT_CACHE_TTL_S:
            return json.loads(row["results_json"])
    except (ValueError, json.JSONDecodeError):
        pass
    return []


async def _torrents_live(conn: sqlite3.Connection, query: str, anime: bool,
                         imdb_id: str = "") -> list[dict]:
    """Живой опрос трекеров + запись в кеш (Redis + SQLite)."""
    items = await search_all_trackers(query, imdb_id=imdb_id, anime=anime)
    norm_q = query.strip().lower()
    if norm_q:
        try:
            conn.execute(
                "INSERT OR REPLACE INTO torrent_cache (query, results_json, created_at) VALUES (?,?,?)",
                (norm_q, json.dumps(items, ensure_ascii=False), now_iso()),
            )
            conn.commit()
        except sqlite3.OperationalError:
            conn.rollback()  # воркер пишет — кеш подождёт следующего раза
        r = get_redis()
        if r is not None:
            try:
                await r.set(_torrent_cache_key(norm_q), json.dumps(items, ensure_ascii=False),
                            ex=TORRENT_CACHE_TTL_S)
            except Exception:
                pass
    return items


@app.get("/api/torrents")
async def torrents(
    q: str = "",
    title_id: str = "",
    conn: sqlite3.Connection = Depends(get_db),
):
    """Раздачи по запросу (или по тайтлу каталога, с его IMDb id для EZTV).
    Пустой результат возможен: трекеры капризны, ответ всё равно мгновенный."""
    query = q.strip() or ""
    # Для тайтла берём имя как запрос (и для локального из titles, и для внешнего
    # из external_titles — иначе у внешних, вроде shi59193 «Реинкарнация
    # безработного», запрос пуст и трекеры отдают случайное «популярное»).
    imdb_id = _title_imdb_id(conn, title_id) if title_id else ""
    is_anime = False
    if not query and title_id:
        if title_id.startswith("shi"):
            query, is_anime = tracker_query_for_title(conn, title_id)
        else:
            row = conn.execute("SELECT title,category FROM titles WHERE id = ?", (title_id,)).fetchone()
            if row:
                query = (row["title"] or "").strip()
                is_anime = row["category"] == "anime"
    norm_q = query.strip().lower()
    cache_key = _torrent_cache_key(norm_q) if norm_q else ""
    r = get_redis()

    if norm_q:
        # 1. Redis — горячий кеш (быстрее SQLite).
        if r is not None:
            try:
                raw = await r.get(cache_key)
                if raw:
                    return json.loads(raw)
            except Exception:
                pass

    # 2. SQLite-кеш (общий с заказом) → живой опрос трекеров + запись.
    items = _torrents_cached(conn, query, is_anime, imdb_id)
    if not items and norm_q:
        items = await _torrents_live(conn, query, is_anime, imdb_id)
        if r is not None:
            try:
                await r.set(cache_key, json.dumps(items, ensure_ascii=False),
                            ex=TORRENT_CACHE_TTL_S)
            except Exception:
                pass
    # Сортировка по сезону тайтла: раздачи нужного сезона и комплекты без
    # маркировки — вперёд, чужие сезоны (S3 у первого сезона) — вниз.
    want_season = _title_season_raw(conn, title_id) if title_id.startswith("shi") else None
    return _rank_torrents(items, want_season)


class TorrentPeekIn(BaseModel):
    magnet: str = Field(min_length=8)


# Просмотр содержимого торрента ДО скачивания — дорогой (aria2 качает метаданные,
# ~2-10с): кешируем по magnet на сутки, повторные запросы мгновенные.
TORRENT_PEEK_TTL_S = 24 * 3600


@app.post("/api/torrents/peek")
async def torrent_peek(body: TorrentPeekIn, conn: sqlite3.Connection = Depends(get_db)):
    """Файлы внутри магнита БЕЗ скачивания данных (только метаданные).
    Кеш torrent_peek_cache (magnet -> json) на 24ч — не дёргаем aria2 лишний раз.
    Для неавторизованного тоже ок: список файлов не секрет, а смотреть полезно."""
    magnet = body.magnet.strip()
    row = conn.execute(
        "SELECT peek_json, created_at FROM torrent_peek_cache WHERE magnet = ?", (magnet,)
    ).fetchone()
    if row:
        try:
            created = datetime.fromisoformat(row["created_at"])
            if (datetime.now(timezone.utc) - created).total_seconds() < TORRENT_PEEK_TTL_S:
                return {"cached": True, **json.loads(row["peek_json"])}
        except (ValueError, json.JSONDecodeError):
            pass
    try:
        peek = await asyncio.to_thread(DLMOD.peek_torrent_files, magnet)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    conn.execute(
        "INSERT OR REPLACE INTO torrent_peek_cache (magnet, peek_json, created_at) VALUES (?,?,?)",
        (magnet, json.dumps(peek, ensure_ascii=False), now_iso()),
    )
    conn.commit()
    return {"cached": False, **peek}


# ----------------------- Очередь заказов + стриминг ------------------------ #
# «Заказать» (авторизованный): берём лучшую magnet из трекерного поиска,
# ставим в очередь, воркер качает через aria2 → 'ready' → плеер по Range.

class OrderIn(BaseModel):
    title_id: str = Field(alias="titleId")
    episode: int = Field(ge=1, default=1)
    # Выбранная пользователем раздача (magnet из списка «Где скачать»).
    # Если передана — заказ всегда уходит на одобрение админа (force pending).
    magnet: str = ""

    class Config:
        populate_by_name = True


@app.get("/api/orders")
def my_orders(conn: sqlite3.Connection = Depends(get_db),
              user: sqlite3.Row = Depends(auth_required)):
    """Свои заказы (статус, прогресс, превью) — для «Мои загрузки»."""
    return DLMOD.orders_for_user(conn, user["id"])


@app.post("/api/orders")
async def order_torrent(body: OrderIn,
                        conn: sqlite3.Connection = Depends(get_db),
                        user: sqlite3.Row = Depends(auth_required)):
    """Поставить тайтл в очередь скачивания. Источник magnet — первый ответ
    трекерного поиска с максимальным числом сидов.
    Логика одобрения:
      * АДМИН — качает сразу (без подтверждения): выбранная и автовыбор.
      * Обычный юзер: выбранная раздача (concrete magnet) — на одобрение;
        автовыбор — сразу в очередь, если раздача не тяжёлая (>50 ГБ)."""
    title_id = body.title_id
    # Название тайтла: для каталога — из titles, для внешних (shi…/tt… /
    # Shikimori/OMDB-поиск) — из external_titles (иначе 404 «Тайтл не найден»).
    row = conn.execute("SELECT title FROM titles WHERE id = ?", (title_id,)).fetchone()
    if row is not None:
        run_title = row["title"]
    else:
        ext = get_external_title(conn, title_id)
        if ext is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
        run_title = ext.get("title") or title_id
    imdb_id = _title_imdb_id(conn, title_id)
    # Запрос для трекеров: у shi-тайтлов латинское имя франшизы (Mushoku Tensei),
    # иначе nyaa/rutor не найдут аниме по русскому названию (было 404 «Нет раздач»).
    track_q, is_anime = tracker_query_for_title(conn, title_id, run_title)
    # Кеш раздач общий с «Где скачать»: живой опрос 20-30с не повторяем на каждый
    # клик (5 кликов = 5 параллельных опросов → гонка INSERT → database is locked).
    items = _torrents_cached(conn, track_q, is_anime, imdb_id)
    if not items:
        items = await _torrents_live(conn, track_q, is_anime, imdb_id)
    if not items:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "Нет раздач на трекерах — заказ не создан.")
    # Раздачи НУЖНОГО сезона тайтла вперёд — автовыбор не возьмёт «S3» для 1-го сезона.
    want_season = _title_season_raw(conn, title_id) if title_id.startswith("shi") else None
    items = _rank_torrents(items, want_season)

    # Пользователь выбрал конкретную раздачу из списка «Где скачать».
    chosen = body.magnet.strip()
    if chosen:
        best = next((t for t in items if t.get("magnet") == chosen), None)
        if best is None:
            # Magnet из свежего поиска мог не вернуться (запрос/кеш раздач разошлись) —
            # не отвергаем выбор: берём размер из кеша раздач или используем как есть.
            size_cache = 0
            cached = conn.execute(
                "SELECT results_json FROM torrent_cache"
            ).fetchall()
            for crow in cached:
                try:
                    for t in json.loads(crow["results_json"]):
                        if t.get("magnet") == chosen:
                            size_cache = t.get("sizeBytes") or 0
                            break
                except json.JSONDecodeError:
                    continue
            best = {"magnet": chosen, "source": "", "title": run_title,
                    "sizeBytes": size_cache, "seeds": 0, "tracker": "", "trackerName": ""}
        # Выбранная раздача: админ качает сразу, обычный юзер — на одобрение.
        force_pending = not bool(user["is_admin"])
    else:
        # Автовыбор: раздача с максимальным числом сидов (быстрее качается),
        # но среди ПОДХОДЯЩИХ по сезону (нужный сезон или комплект без метки) —
        # чтобы для 1-го сезона не взять «S3» с большими сидами.
        def _season_ok(t: dict) -> bool:
            if want_season is None:
                return True
            st = _torrent_season(t.get("title") or "")
            return st is None or want_season in st
        ok_items = [t for t in items if _season_ok(t)] or items
        best = max(ok_items, key=lambda t: t.get("seeds", 0))
        # Без выбора пользователя: только тяжёлые (>50 ГБ) ждут одобрения.
        # Админ не ждёт даже тяжёлые — он сам себе разрешение.
        force_pending = bool(user["is_admin"]) is False and best.get("sizeBytes", 0) >= DLMOD.HEAVY_SIZE_BYTES

    # Аналоги: остальные magnet-раздачи этого тайтла (+ другие размеры копий) —
    # админ может выбрать их в панели, если выбранную надо заменить.
    alternatives = [
        {k: t.get(k, "") for k in ("tracker", "trackerName", "title", "size", "seeds", "magnet")}
        for t in items if t.get("magnet") and t["magnet"] != best.get("magnet")
    ][:6]
    order, awaiting = DLMOD.create_order(
        conn, user["id"], title_id, body.episode,
        best.get("source", ""), best.get("magnet", ""),
        best.get("title", run_title),
        size_bytes=best.get("sizeBytes") or 0,
        alternatives=alternatives,
        force_pending=force_pending,
    )
    _log_activity(conn, user["id"], "order", title_id, (best.get("title") or "")[:80])
    # ответ включает флаг awaiting, чтобы фронт показал «ждёт одобрения админа».
    return {"order": DLMOD.order_info(conn, order["id"]), "started": not awaiting, "awaiting": awaiting}


@app.delete("/api/orders/{order_id}")
def cancel_order(order_id: str,
                 conn: sqlite3.Connection = Depends(get_db),
                 user: sqlite3.Row = Depends(auth_required)):
    """Отменить СВОЙ заказ. Можно только неподтверждённый/отклонённый
    (pending/rejected): одобренные загрузки пользователь лишь смотрит,
    удаляет их админ."""
    ok, err = DLMOD.delete_order(conn, order_id, user["id"])
    if not ok:
        raise HTTPException(status.HTTP_403_FORBIDDEN if err.startswith("Заказ уже") else status.HTTP_404_NOT_FOUND, err)
    return {"deleted": True}


# ------------------------------ Панель админа ------------------------------- #
# Админ (флаг is_admin в users) управляет загрузками: видит все заказы,
# одобряет/отклоняет тяжёлые (>50 ГБ), которые воркер не трогает, и может
# выбрать аналог — другой magnet той же раздачи/тайтла.

def admin_required(authorization: str | None = Header(default=None),
                   nnir_token: str | None = Cookie(default=None),
                   conn: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    """Как auth_required, но дополнительно проверяет флаг is_admin."""
    user = auth_required(authorization, nnir_token, conn)
    if not user["is_admin"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нужны права администратора.")
    return user


@app.get("/api/admin/orders")
def admin_orders(conn: sqlite3.Connection = Depends(get_db),
                 user: sqlite3.Row = Depends(admin_required)):
    """Все заказы для панели админа: статус, прогресс, размер, аналоги, автор."""
    return DLMOD.all_orders(conn)


@app.post("/api/admin/orders/{order_id}/webcopy")
async def admin_build_webcopy(order_id: str,
                              user: sqlite3.Row = Depends(admin_required)):
    """Собрать браузерную копию (AAC) вручную: для уже скачанных заказов."""
    asyncio.get_running_loop().create_task(build_web_copies(order_id))
    return {"started": True, "note": "копия собирается в фоне, статус — в mediaInfo заказа"}


@app.post("/api/discover/run")
async def discover_run(limit: int = Query(default=0, ge=0, le=500),
                       user: sqlite3.Row = Depends(admin_required)):
    """Ручной запуск наполнения (ночной cron делает то же самое сам).

    limit — сколько максимум новых тайтлов добавить за прогон (0 = значение
    из NNIR_DISCOVER_MAX). Работает в фоне, статус — в /api/discover/status.
    """
    asyncio.get_running_loop().create_task(_discover_background(limit or None))
    return {"started": True, "note": "наполнение идёт в фоне — статус в /api/discover/status"}


@app.get("/api/discover/status")
def discover_status(conn: sqlite3.Connection = Depends(get_db),
                    user: sqlite3.Row = Depends(admin_required)):
    """Журнал прогонов + что уже видели у источников (для проверки дедупликации)."""
    runs = [dict(r) for r in conn.execute(
        "SELECT * FROM discover_runs ORDER BY id DESC LIMIT 10"
    ).fetchall()]
    by_source = [dict(r) for r in conn.execute(
        "SELECT source, status, COUNT(*) AS count FROM discover_seen GROUP BY source, status ORDER BY source"
    ).fetchall()]
    return {
        "enabled": DISCOVER_ENABLED,
        "hour": DISCOVER_HOUR,
        "max_new": DISCOVER_MAX_NEW,
        "queries": [q["name"] for q in DISC.available_queries()],
        "titles_total": conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0],
        "seen": by_source,
        "runs": runs,
    }


class ApproveIn(BaseModel):
    magnet: str = ""   # если админ выбрал аналог


@app.post("/api/admin/orders/{order_id}/approve")
def admin_approve(order_id: str, body: ApproveIn,
                  conn: sqlite3.Connection = Depends(get_db),
                  user: sqlite3.Row = Depends(admin_required)):
    """Одобрить тяжёлый заказ → в очередь. Дополнительно можно заменить magnet
    на аналог (другую копию тайтла из альтернатив)."""
    order = DLMOD.approve_order(conn, order_id, user["id"], body.magnet)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "Заказ не найден или не ждёт одобрения.")
    return {"order": DLMOD.order_info(conn, order_id), "started": True}


@app.post("/api/admin/orders/{order_id}/reject")
def admin_reject(order_id: str,
                 conn: sqlite3.Connection = Depends(get_db),
                 user: sqlite3.Row = Depends(admin_required)):
    """Отклонить тяжёлый заказ — помечается rejected, воркер не трогает."""
    order = DLMOD.reject_order(conn, order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    return {"order": DLMOD.order_info(conn, order_id), "rejected": True}


@app.delete("/api/admin/orders/{order_id}")
def admin_delete(order_id: str,
                 conn: sqlite3.Connection = Depends(get_db),
                 user: sqlite3.Row = Depends(admin_required)):
    """Админ удаляет заказ полностью: из БД + скачанные файлы с диска."""
    if not DLMOD.admin_delete_order(conn, order_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    return {"deleted": True}


@app.post("/api/admin/upload")
async def admin_upload(archive: UploadFile = File(...),
                       title_id: str = Query(...),
                       conn: sqlite3.Connection = Depends(get_db),
                       user: sqlite3.Row = Depends(admin_required)):
    """Админ загружает свой архив (.zip с видео/сериями) прямо на тайтл —
    без торрента. Распаковывается, серии определяются автоматически, заказ готов
    к просмотру сразу. Размер лимитируем (50 МБ), чтобы не забивать диск."""
    row = conn.execute("SELECT title FROM titles WHERE id = ?", (title_id,)).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    MAX_UPLOAD = 50 * 1024 * 1024
    data = await archive.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Архив больше 50 МБ")
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Пустой файл")
    try:
        oid = DLMOD.create_upload_order(conn, user["id"], title_id,
                                        row["title"] or title_id, data)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return {"order": DLMOD.order_info(conn, oid)}


@app.get("/api/stream/{order_id}")
def stream_order(order_id: str, episode: int | None = Query(default=None, ge=0),
                 conn: sqlite3.Connection = Depends(get_db),
                 user: sqlite3.Row = Depends(stream_auth)):
    """Видео-файл заказа с поддержкой Range (HTML5-видео ищет по файлу).
    Авторизация — ?token=… (в <video src> нельзя приложить Bearer-заголовок),
    поэтому токен передаётся query-параметром. Range запрашивает сам браузер.
    Для сериала: ?episode=N выбирает конкретную серию из files_json; 0 или
    отсутствует — первая серия (фронт шлёт episode=0 как «первая»).
    Отметка просмотра — см. POST /api/watch (эпизод/позиция).
    Суффикс /{id}.mp4 принимается и срезается: плееру (VidStack) нужно
    расширение в URL, чтобы определить тип медиа."""
    # /api/stream/<id>.mp4 → order_id=<id> (плееру нужен суффикс для определения типа)
    if order_id.lower().endswith((".mp4", ".mkv", ".webm", ".m4v")):
        order_id = order_id.rsplit(".", 1)[0]
    info = DLMOD.order_info(conn, order_id)
    if info is None or info["user_id"] != user["id"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден")
    if info["status"] != DLMOD.READY or not info.get("filePath"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Файл ещё не готов")
    path = Path(info["filePath"])
    # ?episode=N — серия из files (пути сохранены rel в files_json при готовности).
    # episode=0/None = первая (filePath по умолчанию); >0 ищем среди files.
    if episode:
        matches = [f for f in info.get("files", [])
                   if f.get("episode") == episode and f.get("rel")]
        for f in matches:
            cand = DLMOD.STREAMS_DIR / f["rel"]
            if cand.exists():
                path = cand
                break
        else:
            # Дубли эпизодов (несколько файлов одной серии) — возьмём первый
            # существующий среди совпавших номеров; иначе честный 404.
            for f in info.get("files", []):
                if f.get("episode") == episode and f.get("rel"):
                    cand = DLMOD.STREAMS_DIR / f["rel"]
                    if cand.exists():
                        path = cand
                        break
            else:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Серия не найдена")
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл пропал с диска")
    # Браузеры не декодируют AC-3/DTS: если рядом уже собран `<имя>.web.mp4`
    # (видео copy + AAC, см. backend/media.py), отдаём его. Иначе — оригинал:
    # Chrome часть AC-3 играет, остальные получат «формат не поддерживается»,
    # а копия доедет в фоне после заказа.
    web_copy = MEDIA.web_path_for(path)
    if web_copy.exists() and web_copy.stat().st_size > 1024 * 1024:
        path = web_copy
    # Content-Type по реальному расширению: mkv ≠ mp4, браузер откажется
    # парсить Matroska как video/mp4 (висит на networkState=LOADING).
    media = {
        ".mp4": "video/mp4", ".m4v": "video/mp4",
        ".mkv": "video/x-matroska", ".webm": "video/webm",
        ".avi": "video/x-msvideo", ".mov": "video/quicktime",
        ".ts": "video/mp2t", ".mpg": "video/mpeg", ".flv": "video/x-flv",
    }.get(path.suffix.lower(), "video/mp4")
    return FileResponse(path, media_type=media)


@app.get("/api/stream/{order_id}/preview")
def stream_preview(order_id: str, conn: sqlite3.Connection = Depends(get_db),
                   user: sqlite3.Row = Depends(stream_auth)):
    """Превью-кадр скачанного файла (генерируется ffmpeg при готовности)."""
    info = DLMOD.order_info(conn, order_id)
    if info is None or info["user_id"] != user["id"] or info["status"] != DLMOD.READY or not info["preview"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нет превью")
    path = DLMOD.STREAMS_DIR / info["preview"]
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нет превью")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/stream/{order_id}/episode-preview")
def stream_episode_preview(order_id: str, episode: int = Query(default=0, ge=0),
                           conn: sqlite3.Connection = Depends(get_db),
                           user: sqlite3.Row = Depends(stream_auth)):
    """Кадр-миниатюра конкретной серии для списка эпизодов в плеере."""
    info = DLMOD.order_info(conn, order_id)
    if info is None or info["user_id"] != user["id"] or info["status"] != DLMOD.READY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден")
    path = Path(info.get("filePath") or "")
    if episode:
        match = next((f for f in info.get("files", [])
                      if f.get("episode") == episode and f.get("rel")), None)
        if match:
            candidate = (DLMOD.STREAMS_DIR / match["rel"]).resolve()
            try:
                candidate.relative_to(DLMOD.STREAMS_DIR.resolve())
            except ValueError:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл серии не найден")
            path = candidate
    preview = DLMOD.episode_preview_path(path)
    if not preview:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нет превью серии")
    return FileResponse(preview, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def _chapter_file(info: dict, episode: int | None) -> Path:
    """Файл, из которого читаем главы: тот же выбор серии, что у /api/stream.
    Веб-копию (AAC) не берём: главы живут в оригинале (mkv/mp4), у копии их нет."""
    path = Path(info.get("filePath") or "")
    if episode:
        for f in info.get("files", []):
            if f.get("episode") == episode and f.get("rel"):
                cand = DLMOD.STREAMS_DIR / f["rel"]
                if cand.exists():
                    path = cand
                    break
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл пропал с диска")
    return path


@app.get("/api/stream/{order_id}/chapters")
def stream_chapters(order_id: str, episode: int | None = Query(default=None, ge=0),
                    conn: sqlite3.Connection = Depends(get_db),
                    user: sqlite3.Row = Depends(stream_auth)):
    """Главы видеофайла ({title, start, end, dur}) — как секции на YouTube.
    Лениво читаются ffprobe -show_chapters из контейнера (mkv/mp4): это
    настоящие главы, что кладут рипперы (Intro / Part A / Part B / OP / PV…).
    Кеш в памяти на час. Тот же выбор файла, что и в /api/stream (эпизод)."""
    info = DLMOD.order_info(conn, order_id)
    if info is None or info["user_id"] != user["id"] or info["status"] != DLMOD.READY or not info.get("filePath"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден")
    return DLMOD.probe_chapters(_chapter_file(info, episode))


@app.get("/api/stream/{order_id}/chapters.vtt")
def stream_chapters_vtt(order_id: str, episode: int | None = Query(default=None, ge=0),
                        conn: sqlite3.Connection = Depends(get_db),
                        user: sqlite3.Row = Depends(stream_auth)):
    """Те же главы, но как WebVTT для `<track kind="chapters">` в плеере.
    Отдельный маршрут от JSON-версии: `<track src>` не умеет Bearer-заголовок,
    поэтому токен идёт в query — ровно как у /api/stream. VidStack по этому
    треку режет таймлайн на секции и подписывает их в превью."""
    info = DLMOD.order_info(conn, order_id)
    if info is None or info["user_id"] != user["id"] or info["status"] != DLMOD.READY or not info.get("filePath"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден")
    body = DLMOD.chapters_vtt(DLMOD.probe_chapters(_chapter_file(info, episode)))
    return Response(body, media_type="text/vtt; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=3600"})


# ------------------------------ Авторизация --------------------------------- #

@app.post("/api/auth/register")
def register(body: RegisterIn):
    """Шаг 1: проверяем почту и «отправляем код» (в демо возвращаем его)."""
    email = body.email.lower()
    conn = open_db()
    try:
        exists = conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
        if exists:
            raise HTTPException(status.HTTP_409_CONFLICT, "Такой email уже зарегистрирован.")
    finally:
        conn.close()

    code = f"{secrets.randbelow(900000) + 100000}"
    reg_codes[email] = {
        "code": code, "name": body.name, "password": body.password,
        "expires": datetime.now(timezone.utc).timestamp() + REG_CODE_TTL_S,
    }
    return {"code": code}


@app.post("/api/auth/verify")
def verify(body: VerifyIn, response: Response):
    """Шаг 2: проверка 6-символьного кода → создание аккаунта + токен."""
    # Код в POST без email — на ПР3 отправляется вместе с кодом; в демо ищем единственный
    # неистёкший код с совпадением. Для учебного проекта достаточно.
    now = datetime.now(timezone.utc).timestamp()
    match = None
    for email, rec in list(reg_codes.items()):
        if rec["code"] == body.code and rec["expires"] > now:
            match = (email, rec)
            break
    if match is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный или истёкший код.")

    email, rec = match
    conn = open_db()
    try:
        user_id = "u-" + secrets.token_hex(8)
        color = pick_color(rec["name"])
        # Первый зарегистрированный становится админом (пока пусто в NNIR_ADMIN_EMAIL) —
        # так панель /admin сразу доступна владельцу, без ручной правки БД.
        is_first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        admin_flag = 1 if (is_first or (_env.get("NNIR_ADMIN_EMAIL") or "").strip().lower() == email.lower()) else 0
        conn.execute(
            "INSERT INTO users (id, name, email, password_hash, avatar_color, is_admin, created_at) VALUES (?,?,?,?,?,?,?)",
            (user_id, rec["name"], email, hash_password(rec["password"]), color, admin_flag, now_iso()),
        )
        token = new_session(conn, user_id)
        conn.commit()
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if admin_flag:
            print(f"[admin] {email} назначен администратором (первый пользователь / NNIR_ADMIN_EMAIL)")
    finally:
        conn.close()
    del reg_codes[email]
    _set_session_cookie(response, token)
    return {"user": row_to_user(user), "token": token}


def new_session(conn: sqlite3.Connection, user_id: str) -> str:
    token = "tok-" + secrets.token_hex(24)
    conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?,?,?)", (token, user_id, now_iso()))
    return token


# Cookie сессии: её видит серверный рендер (SSR), поэтому шапка сразу приходит
# с именем пользователя, без «мигания» гостя до гидратации. HttpOnly — JS
# токен не читает, SameSite=Lax — чужие сайты его не отправляют.
SESSION_COOKIE = "nnir_" "token"
SESSION_COOKIE_MAX_AGE = 30 * 24 * 3600


def _token_from(authorization: str | None, cookie_token: str | None) -> str | None:
    """Токен из Bearer-заголовка или из cookie сессии (Bearer приоритетнее)."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip() or None
    return (cookie_token or "").strip() or None


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


def pick_color(name: str) -> str:
    palette = ["#ff4d8d", "#b14cff", "#ff2e63", "#7c6cff", "#ff9f45", "#3ddc97"]
    h = sum(ord(ch) for ch in name) % 997
    return palette[h % len(palette)]


@app.post("/api/auth/login")
def login(body: LoginIn, response: Response, conn: sqlite3.Connection = Depends(get_db)):
    user = conn.execute("SELECT * FROM users WHERE email = ?", (body.email.lower(),)).fetchone()
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Аккаунт с такой почтой не найден.")
    if not verify_password(body.password, user["password_hash"]):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный пароль.")
    token = new_session(conn, user["id"])
    conn.commit()
    _set_session_cookie(response, token)
    return {"user": row_to_user(user), "token": token}


@app.post("/api/auth/logout")
def logout(response: Response,
           authorization: str | None = Header(default=None),
           nnir_token: str | None = Cookie(default=None),
           conn: sqlite3.Connection = Depends(get_db)):
    token = _token_from(authorization, nnir_token)
    if token:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: sqlite3.Row = Depends(auth_required)):
    return row_to_user(user)


# ------------------------------ Избранное ---------------------------------- #

@app.get("/api/favorites")
def favorites(user: sqlite3.Row = Depends(auth_required), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT title_id FROM favorites WHERE user_id = ? ORDER BY created_at DESC", (user["id"],)
    ).fetchall()
    return {"ids": [r["title_id"] for r in rows]}


@app.post("/api/titles/{title_id}/like")
def like(title_id: str, user: sqlite3.Row = Depends(auth_required), conn: sqlite3.Connection = Depends(get_db)):
    # Лайк можно ставить и внешним тайтлам (shi…/tt… из OMDB/Shikimori-поиска).
    exists = conn.execute("SELECT 1 FROM titles WHERE id = ?", (title_id,)).fetchone()
    if exists is None:
        ext = get_external_title(conn, title_id)
        if ext is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    had = conn.execute(
        "SELECT 1 FROM favorites WHERE user_id = ? AND title_id = ?", (user["id"], title_id)
    ).fetchone()
    if had:
        conn.execute("DELETE FROM favorites WHERE user_id = ? AND title_id = ?", (user["id"], title_id))
        liked = False
    else:
        conn.execute("INSERT OR IGNORE INTO favorites (user_id, title_id, created_at) VALUES (?,?,?)",
                     (user["id"], title_id, now_iso()))
        liked = True
    conn.commit()
    if liked:
        _log_activity(conn, user["id"], "favorite", title_id)
    likes = conn.execute("SELECT COUNT(*) FROM favorites WHERE title_id = ?", (title_id,)).fetchone()[0]
    return {"liked": liked, "likes": likes}


# ------------------------------ Комментарии --------------------------------- #

@app.get("/api/comments")
def comments(title: str = "", conn: sqlite3.Connection = Depends(get_db)):
    if title:
        rows = conn.execute(
            "SELECT * FROM comments WHERE title_id = ? ORDER BY created_at DESC", (title,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM comments ORDER BY created_at DESC").fetchall()
    return [
        {
            "id": r["id"], "titleId": r["title_id"], "authorId": r["author_id"],
            "authorName": r["author_name"], "authorColor": r["author_color"],
            "text": r["text"], "createdAt": r["created_at"], "likes": r["likes"],
        }
        for r in rows
    ]


@app.post("/api/comments")
def add_comment(body: CommentIn, title_id: str = "", user: sqlite3.Row = Depends(auth_required),
                conn: sqlite3.Connection = Depends(get_db)):
    if not title_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Нужен параметр ?title_id=")
    t = conn.execute("SELECT 1 FROM titles WHERE id = ?", (title_id,)).fetchone()
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    cid = "c-" + secrets.token_hex(6)
    conn.execute(
        """INSERT INTO comments (id, title_id, author_id, author_name, author_color, text, created_at) VALUES (?,?,?,?,?,?,?)""",
        (cid, title_id, user["id"], user["name"], user["avatar_color"], body.text.strip(), now_iso()),
    )
    conn.commit()
    return {"id": cid, "titleId": title_id, "authorId": user["id"], "authorName": user["name"],
            "authorColor": user["avatar_color"], "text": body.text.strip(), "createdAt": now_iso(), "likes": 0}


# ------------------------------ История просмотра --------------------------- #

def _log_activity(conn: sqlite3.Connection, user_id: str, kind: str, title_id: str, detail: str = ""):
    """Запись в ленту «Недавние» (watch/order/favorite/magnet). Не критичная —
    сбой не должен ронять основной запрос (когда воркер держит write-lock)."""
    try:
        conn.execute(
            "INSERT INTO activity (user_id, type, title_id, detail, created_at) VALUES (?,?,?,?,?)",
            (user_id, kind, title_id, detail, now_iso()),
        )
        conn.commit()
    except sqlite3.OperationalError:
        try:
            conn.rollback()
        except Exception:
            pass


class ActivityIn(BaseModel):
    type: str = Field(pattern="^(watch|order|favorite|magnet)$")
    titleId: str
    detail: str = ""


@app.post("/api/activity")
def log_activity(body: ActivityIn, user: sqlite3.Row = Depends(auth_required),
                 conn: sqlite3.Connection = Depends(get_db)):
    """Событие для ленты «Недавние»: magnet-клик и пр. (просмотры/заказы/лайки
    логируются самими эндпоинтами)."""
    _log_activity(conn, user["id"], body.type, body.titleId, body.detail[:120])
    return {"ok": True}


@app.get("/api/activity")
def activity(user: sqlite3.Row = Depends(auth_required),
             conn: sqlite3.Connection = Depends(get_db)):
    """Лента «Недавние»: последние взаимодействия пользователя — просмотры,
    заказы, избранное, magnet-клики. Единый хронологический ряд, самые свежие
    первыми (по времени события)."""
    rows = conn.execute(
        """SELECT type, title_id, detail, created_at FROM activity
           WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 50""",
        (user["id"],),
    ).fetchall()
    return [{
        "type": r["type"], "titleId": r["title_id"], "detail": r["detail"],
        "createdAt": r["created_at"],
    } for r in rows]


@app.get("/api/watch")
def watch(user: sqlite3.Row = Depends(auth_required), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        """SELECT title_id, progress, episode, position, duration, updated_at FROM watch_progress
           WHERE user_id = ? ORDER BY updated_at DESC LIMIT 8""", (user["id"],)
    ).fetchall()
    return [{
        "titleId": r["title_id"], "progress": r["progress"], "episode": r["episode"],
        "position": r["position"], "duration": r["duration"], "updatedAt": r["updated_at"],
    } for r in rows]


@app.post("/api/watch")
def set_watch(body: WatchIn, user: sqlite3.Row = Depends(auth_required),
              conn: sqlite3.Connection = Depends(get_db)):
    t = conn.execute("SELECT 1 FROM titles WHERE id = ?", (body.titleId,)).fetchone()
    if t is None:
        ext = get_external_title(conn, body.titleId)
        if ext is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    iso = now_iso()
    conn.execute(
        """INSERT INTO watch_progress (user_id, title_id, progress, episode, position, duration, updated_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(user_id, title_id) DO UPDATE SET
             progress = ?, episode = ?, position = ?, duration = ?, updated_at = ?""",
        (user["id"], body.titleId, body.progress, body.episode, body.position, body.duration, iso,
         body.progress, body.episode, body.position, body.duration, iso),
    )
    conn.commit()
    _log_activity(conn, user["id"], "watch", body.titleId)
    return {"ok": True}


# Приложение слушает 0.0.0.0 — в контейнере доступно для nginx.
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)