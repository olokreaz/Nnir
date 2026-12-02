"""Свой доступ мозга к каталогу: titles, external_titles, discover_*.

Раньше всё это жило в data (/internal/titles и соседние ручки). Каталог —
домен мозга, поэтому он читает и пишет его сам.

Особенность: часть кода мозга синхронная (обработчики FastAPI `def` выполняются
в threadpool), а asyncpg умеет только async и привязан к event loop, где создан
пул. Поэтому:
  * пул кешируется по event loop (свой на главный цикл и свой на фоновый);
  * `run_sync(...)` выполняет корутину в отдельном фоновом цикле — вызывать можно
    и из потока, и из самого цикла, взаимной блокировки нет.
"""

from __future__ import annotations

import json
import logging
from datetime import timezone
from typing import Any

from core_db import available, pool, run_sync  # noqa: F401 — общий слой доступа

log = logging.getLogger("nnir.core")


def _iso(dt) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_list(value) -> Any:
    if value in (None, "", b""):
        return []
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return []


# --------------------------------- Каталог ---------------------------------- #

TITLE_SELECT = """
    SELECT t.id, t.title, t.year, t.genre, t.rating, t.category, t.description,
           t.poster, t.backdrop, t.duration, t.seasons, t.added_at, t.cast_list,
           t.tags, t.awards, t.stills, t.ai_summary, t.featured,
           t.imdb_id, t.tmdb_id, t.kp_id, t.shikimori_id, t.omdb,
           t.lookup_imdb_id, t.lookup_source,
           COALESCE(f.cnt, 0) AS likes
    FROM titles t
    LEFT JOIN (SELECT title_id, COUNT(*) AS cnt FROM favorites GROUP BY title_id) f
           ON f.title_id = t.id
"""


def _json_list(value) -> Any:
    if value in (None, "", b""):
        return []
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return []


def _iso(dt) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _title_dto(r) -> dict[str, Any]:
    """Публичная форма (как отдавал data): без внутренних id."""
    dto: dict[str, Any] = {
        "id": r["id"],
        "title": r["title"],
        "year": r["year"],
        "genre": r["genre"] or "",
        "rating": float(r["rating"] or 0),
        "category": r["category"] or "",
        "description": r["description"] or "",
        "poster": r["poster"] or "",
        "likes": int(r["likes"] or 0),
        "addedAt": _iso(r["added_at"]),
        "cast": _json_list(r["cast_list"]),
        "tags": _json_list(r["tags"]),
        "awards": _json_list(r["awards"]),
        "stills": _json_list(r["stills"]),
        "aiSummary": r["ai_summary"],
        "featured": bool(r["featured"]),
    }
    if r["duration"] is not None:
        dto["duration"] = r["duration"]
    if r["seasons"] is not None:
        dto["seasons"] = r["seasons"]
    return dto


def _title_full(r) -> dict[str, Any]:
    """Внутренняя форма для обогащения: публичные поля + id источников и omdb."""
    dto = _title_dto(r)
    dto.update(
        {
            "backdrop": r["backdrop"] or "",
            "imdbId": r["imdb_id"] or "",
            "tmdbId": r["tmdb_id"] or "",
            "kpId": r["kp_id"] or "",
            "shikimoriId": r["shikimori_id"] or "",
            "lookupImdbId": r["lookup_imdb_id"] or "",
            "lookupSource": r["lookup_source"] or "",
            "omdb": _json_list(r["omdb"]) if r["omdb"] else {},
        }
    )
    return dto


async def titles() -> list[dict[str, Any]]:
    """Каталог в публичной форме (для /api/titles, жанров и поиска)."""
    async with (await pool()).acquire() as con:
        rows = await con.fetch(TITLE_SELECT + " ORDER BY lower(t.title)")
    return [_title_dto(r) for r in rows]


async def title_row(title_id: str) -> dict[str, Any] | None:
    """Один тайтл с внутренними полями — для обогащения и поиска раздач."""
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(TITLE_SELECT + " WHERE t.id = $1", title_id)
    return _title_full(row) if row else None


UPSERT_TITLE_SQL = """
INSERT INTO titles (id, title, year, genre, rating, category, description, poster, backdrop,
    duration, seasons, cast_list, tags, awards, stills, ai_summary, featured,
    imdb_id, tmdb_id, kp_id, shikimori_id, omdb, omdb_fetched_at, omdb_error,
    lookup_imdb_id, lookup_source, added_at)
VALUES ($1::text, COALESCE($2::text,''), COALESCE($3::int,0), COALESCE($4::text,''),
    COALESCE($5::double precision,0), COALESCE($6::text,''),
    COALESCE($7::text,''), COALESCE($8::text,''), COALESCE($9::text,''),
    $10::int, $11::int,
    COALESCE($12::jsonb,'[]'::jsonb), COALESCE($13::jsonb,'[]'::jsonb),
    COALESCE($14::jsonb,'[]'::jsonb), COALESCE($15::jsonb,'[]'::jsonb),
    $16::text, COALESCE($17::bool,false),
    COALESCE($18::text,''), COALESCE($19::text,''), COALESCE($20::text,''), COALESCE($21::text,''),
    $22::jsonb, CASE WHEN $22::jsonb IS NULL THEN NULL ELSE now() END, COALESCE($23::text,''),
    COALESCE($24::text,''), COALESCE($25::text,''), COALESCE($26::timestamptz, now()))
ON CONFLICT (id) DO UPDATE SET
    title       = CASE WHEN $2::text IS NULL THEN titles.title ELSE $2 END,
    year        = COALESCE($3, titles.year),
    genre       = CASE WHEN $4::text IS NULL THEN titles.genre ELSE $4 END,
    rating      = COALESCE($5, titles.rating),
    category    = CASE WHEN $6::text IS NULL THEN titles.category ELSE $6 END,
    description = CASE WHEN $7::text IS NULL THEN titles.description ELSE $7 END,
    poster      = CASE WHEN $8::text IS NULL THEN titles.poster ELSE $8 END,
    backdrop    = CASE WHEN $9::text IS NULL THEN titles.backdrop ELSE $9 END,
    duration    = COALESCE($10, titles.duration),
    seasons     = COALESCE($11, titles.seasons),
    cast_list   = CASE WHEN $12::jsonb IS NULL THEN titles.cast_list ELSE $12::jsonb END,
    tags        = CASE WHEN $13::jsonb IS NULL THEN titles.tags ELSE $13::jsonb END,
    awards      = CASE WHEN $14::jsonb IS NULL THEN titles.awards ELSE $14::jsonb END,
    stills      = CASE WHEN $15::jsonb IS NULL THEN titles.stills ELSE $15::jsonb END,
    ai_summary  = COALESCE($16, titles.ai_summary),
    featured    = COALESCE($17, titles.featured),
    imdb_id     = CASE WHEN $18::text IS NULL THEN titles.imdb_id ELSE $18 END,
    tmdb_id     = CASE WHEN $19::text IS NULL THEN titles.tmdb_id ELSE $19 END,
    kp_id       = CASE WHEN $20::text IS NULL THEN titles.kp_id ELSE $20 END,
    shikimori_id= CASE WHEN $21::text IS NULL THEN titles.shikimori_id ELSE $21 END,
    omdb        = CASE WHEN $22::jsonb IS NULL THEN titles.omdb ELSE $22::jsonb END,
    omdb_fetched_at = CASE WHEN $22::jsonb IS NULL THEN titles.omdb_fetched_at ELSE now() END,
    omdb_error  = COALESCE($23, titles.omdb_error),
    lookup_imdb_id = CASE WHEN $24::text IS NULL THEN titles.lookup_imdb_id ELSE $24 END,
    lookup_source  = CASE WHEN $25::text IS NULL THEN titles.lookup_source ELSE $25 END
"""


def _jsonb(value):
    """Список/словарь → jsonb-параметр; None остаётся None («не менять»)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


async def upsert_titles(items: list[dict[str, Any]]) -> int:
    """Вставка/обновление тайтлов. Semантика как в Go: NULL = «не менять»."""
    if not items:
        return 0
    n = 0
    async with (await pool()).acquire() as con:
        async with con.transaction():
            for it in items:
                await con.execute(
                    UPSERT_TITLE_SQL,
                    it.get("id"),
                    it.get("title"),
                    it.get("year"),
                    it.get("genre"),
                    it.get("rating"),
                    it.get("category"),
                    it.get("description"),
                    it.get("poster"),
                    it.get("backdrop"),
                    it.get("duration"),
                    it.get("seasons"),
                    _jsonb(it.get("cast")) if "cast" in it else None,
                    _jsonb(it.get("tags")) if "tags" in it else None,
                    _jsonb(it.get("awards")) if "awards" in it else None,
                    _jsonb(it.get("stills")) if "stills" in it else None,
                    it.get("aiSummary"),
                    it.get("featured"),
                    it.get("imdbId"),
                    it.get("tmdbId"),
                    it.get("kpId"),
                    it.get("shikimoriId"),
                    _jsonb(it.get("omdb")),
                    it.get("omdbError"),
                    it.get("lookupImdbId"),
                    it.get("lookupSource"),
                    it.get("addedAt"),
                )
                n += 1
    return n


# ----------------------------- Внешние тайтлы ------------------------------- #


async def external_titles() -> list[dict[str, Any]]:
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT imdb_id, omdb, poster_local, fetched_at, source_query"
            " FROM external_titles ORDER BY fetched_at DESC"
        )
    return [_external_dto(r) for r in rows]


async def external_title(imdb_id: str) -> dict[str, Any] | None:
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(
            "SELECT imdb_id, omdb, poster_local, fetched_at, source_query"
            " FROM external_titles WHERE imdb_id = $1",
            imdb_id,
        )
    return _external_dto(row) if row else None


def _external_dto(r) -> dict[str, Any]:
    return {
        "imdbId": r["imdb_id"],
        "omdb": _json_list(r["omdb"]) if r["omdb"] else {},
        "posterLocal": r["poster_local"] or "",
        "fetchedAt": _iso(r["fetched_at"]),
        "sourceQuery": r["source_query"] or "",
    }


async def put_external_title(
    imdb_id: str, omdb: dict[str, Any], poster_local: str = "", source_query: str = ""
) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            """
            INSERT INTO external_titles (imdb_id, omdb, poster_local, fetched_at, source_query)
            VALUES ($1, $2::jsonb, COALESCE($3,''), now(), COALESCE($4,''))
            ON CONFLICT (imdb_id) DO UPDATE SET
                omdb = EXCLUDED.omdb,
                poster_local = CASE WHEN EXCLUDED.poster_local = ''
                    THEN external_titles.poster_local ELSE EXCLUDED.poster_local END,
                fetched_at = EXCLUDED.fetched_at,
                source_query = EXCLUDED.source_query
            """,
            imdb_id,
            _jsonb(omdb) or "{}",
            poster_local,
            source_query,
        )


# ------------------------------ Ночное наполнение --------------------------- #


async def seen_put(
    source: str,
    source_id: str,
    title_id: str = "",
    status: str = "seen",
    query: str = "",
) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            """INSERT INTO discover_seen (source, source_id, title_id, status, query, created_at)
               VALUES ($1,$2,$3,$4,$5,now()) ON CONFLICT (source, source_id) DO NOTHING""",
            source,
            source_id,
            title_id,
            status or "seen",
            query,
        )


async def seen_list(source: str) -> dict[str, str]:
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT source_id, status FROM discover_seen WHERE source = $1", source
        )
    return {r["source_id"]: r["status"] for r in rows}


async def seen_stats() -> dict[str, dict[str, int]]:
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT source, status, COUNT(*) AS n FROM discover_seen GROUP BY source, status"
        )
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["source"], {})[r["status"]] = int(r["n"])
    return out


async def run_start() -> int:
    async with (await pool()).acquire() as con:
        return int(
            await con.fetchval("INSERT INTO discover_runs (started_at) VALUES (now()) RETURNING id")
        )


async def run_update(
    run_id: int,
    *,
    queries: int = 0,
    found: int = 0,
    added: int = 0,
    skipped: int = 0,
    errors: str = "",
    finished: str | None = None,
    finished_at: str | None = None,
) -> None:
    # Имя приходит как finished_at из старого вызова — принимаем оба.
    finished = finished or finished_at
    async with (await pool()).acquire() as con:
        await con.execute(
            """UPDATE discover_runs SET queries=$2, found=$3, added=$4, skipped=$5,
                   errors=$6, finished_at = COALESCE($7::timestamptz, finished_at)
               WHERE id=$1""",
            run_id,
            queries,
            found,
            added,
            skipped,
            errors,
            finished or None,
        )


async def runs(limit: int = 10) -> list[dict[str, Any]]:
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            """SELECT id, started_at, finished_at, queries, found, added, skipped, errors
               FROM discover_runs ORDER BY id DESC LIMIT $1""",
            limit,
        )
    return [
        {
            "id": r["id"],
            "startedAt": _iso(r["started_at"]),
            "finishedAt": _iso(r["finished_at"]) if r["finished_at"] else "",
            "queries": r["queries"],
            "found": r["found"],
            "added": r["added"],
            "skipped": r["skipped"],
            "errors": r["errors"] or "",
        }
        for r in rows
    ]


# ------------------------------- Заказы (запись) ---------------------------- #

INSERT_ORDER_SQL = """
INSERT INTO orders (id, user_id, title_id, title, episode, source, magnet, status,
    progress, torrent_size, alternatives, files, created_at, updated_at)
VALUES ($1::text, $2::text, $3::text, $4::text, COALESCE($5::int,1),
    COALESCE($6::text,''), COALESCE($7::text,''), COALESCE($8::text,'queued'),
    COALESCE($9::double precision,0), COALESCE($10::bigint,0),
    COALESCE($11::jsonb,'[]'::jsonb), COALESCE($12::jsonb,'[]'::jsonb), now(), now())
ON CONFLICT (id) DO NOTHING
"""


async def insert_order(payload: dict[str, Any]) -> None:
    """Строка заказа в core; задачу в data ставит отдельный вызов."""
    async with (await pool()).acquire() as con:
        await con.execute(
            INSERT_ORDER_SQL,
            payload.get("id"),
            payload.get("userId") or payload.get("user_id"),
            payload.get("titleId") or payload.get("title_id") or "",
            payload.get("title") or "",
            payload.get("episode") or 1,
            payload.get("source") or "",
            payload.get("magnet") or "",
            payload.get("status") or "queued",
            payload.get("progress"),
            payload.get("torrentSize") or payload.get("torrent_size") or 0,
            _jsonb(payload.get("alternatives")) if payload.get("alternatives") is not None else None,
            None,
        )


async def update_order(order_id: str, patch: dict[str, Any]) -> None:
    """Точечно менять статус/магнит заказа (одобрение, отказ)."""
    async with (await pool()).acquire() as con:
        await con.execute(
            """UPDATE orders SET
                   status = COALESCE($2, status),
                   magnet = COALESCE(NULLIF($3,''), magnet),
                   updated_at = now()
               WHERE id = $1""",
            order_id,
            patch.get("status"),
            patch.get("magnet") or "",
        )


async def delete_order(order_id: str) -> None:
    """Удалить строку заказа (мозг — владелец таблицы orders)."""
    async with (await pool()).acquire() as con:
        await con.execute("DELETE FROM orders WHERE id = $1", order_id)
