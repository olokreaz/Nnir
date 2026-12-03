"""Прямой доступ мозга к своей базе nnir_core.

Шаг 4 разделения (docs/ARCH-SPLIT.md): избранное, комментарии, прогресс и лента
переезжают из data в мозг. Пока здесь только эти таблицы — заказы, авторизация
и модерация продолжают обслуживаться data, поэтому чужих записей не трогаем.

Почему пул, а не «по соединению на запрос»: это тот же Postgres, что у data, но
логически своя база; короткий пул на процесс убирает накладные расходы на connect
внутри одного запроса.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

import asyncpg

log = logging.getLogger("nnir.core")

# Отдельная база мозга. Пусто — значит переезд не включён: эндпоинты вернут 503,
# чтобы не отдавать молча пустые данные.
CORE_DSN = os.getenv("NNIR_CORE_DB_URL", "")

# Пул кешируется по event loop: asyncpg привязан к циклу, где создан, а у мозга
# их два — главный (uvicorn) и фоновый (для синхронных обработчиков).
_pools: dict[int, asyncpg.Pool] = {}
_pools_lock = threading.Lock()

_bg_loop: asyncio.AbstractEventLoop | None = None
_bg_lock = threading.Lock()


def available() -> bool:
    return bool(CORE_DSN)


def _ensure_bg_loop() -> asyncio.AbstractEventLoop:
    global _bg_loop
    with _bg_lock:
        if _bg_loop is None or _bg_loop.is_closed():
            _bg_loop = asyncio.new_event_loop()
            threading.Thread(
                target=_bg_loop.run_forever, name="nnir-core-bg", daemon=True
            ).start()
        return _bg_loop


def run_sync(coro_factory, timeout: float = 15.0):
    """Выполнить корутину из синхронного кода.

    Через отдельный фоновый цикл, а не через asyncio.run: обработчик может быть
    вызван и из потока threadpool, и из самого event loop — оба случая безопасны.
    """
    loop = _ensure_bg_loop()
    return asyncio.run_coroutine_threadsafe(coro_factory(), loop).result(timeout)


async def pool() -> asyncpg.Pool:
    if not CORE_DSN:
        raise RuntimeError("NNIR_CORE_DB_URL не задан")
    key = id(asyncio.get_running_loop())
    existing = _pools.get(key)
    if existing is not None:
        return existing
    with _pools_lock:
        existing = _pools.get(key)
        if existing is None:
            existing = await asyncpg.create_pool(
                dsn=CORE_DSN, min_size=1, max_size=8, command_timeout=15
            )
            _pools[key] = existing
            log.info("nnir_core: пул соединений создан")
    return existing


async def close() -> None:
    for p in list(_pools.values()):
        await p.close()
    _pools.clear()


# ---------------------------------- Доступ ---------------------------------- #


async def user_by_token(token: str) -> dict[str, Any] | None:
    """Пользователь по токену сессии (Bearer или cookie nnir_token)."""
    if not token:
        return None
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT u.id, u.name, u.email, u.avatar_color, u.is_admin, u.banned
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token = $1
            """,
            token,
        )
    return dict(row) if row else None


async def title_exists(title_id: str) -> bool:
    async with (await pool()).acquire() as con:
        return bool(
            await con.fetchval("SELECT EXISTS(SELECT 1 FROM titles WHERE id = $1)", title_id)
        )


async def external_title_exists(title_id: str) -> bool:
    async with (await pool()).acquire() as con:
        return bool(
            await con.fetchval(
                "SELECT EXISTS(SELECT 1 FROM external_titles WHERE id = $1)", title_id
            )
        )


async def log_activity(user_id: str, kind: str, title_id: str, detail: str) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            "INSERT INTO activity (user_id, type, title_id, detail, created_at) VALUES ($1,$2,$3,$4,now())",
            user_id,
            kind,
            title_id,
            detail,
        )


# --------------------------------- Пароли ---------------------------------- #


async def user_by_email(email: str) -> dict[str, Any] | None:
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(
            """SELECT id, name, email, password_hash, avatar_color, is_admin, banned
               FROM users WHERE lower(email) = lower($1)""",
            email,
        )
    return dict(row) if row else None


async def count_users() -> int:
    async with (await pool()).acquire() as con:
        return int(await con.fetchval("SELECT COUNT(*) FROM users"))


async def create_user(
    user_id: str,
    name: str,
    email: str,
    password_hash: str,
    avatar_color: str,
    is_admin: bool,
) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            """INSERT INTO users (id, name, email, password_hash, avatar_color, is_admin, banned, created_at)
               VALUES ($1,$2,$3,$4,$5,$6,false,now())""",
            user_id,
            name,
            email,
            password_hash,
            avatar_color,
            is_admin,
        )


async def create_session(token: str, user_id: str) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES ($1,$2,now())",
            token,
            user_id,
        )


async def delete_session(token: str) -> None:
    async with (await pool()).acquire() as con:
        await con.execute("DELETE FROM sessions WHERE token = $1", token)


async def titles() -> list[dict[str, Any]]:
    """Каталог из nnir_core в форме, которую отдавал data (/internal/titles).

    Мозг читает его сам: каталог — его домен, а data не должна возить 430 КБ
    JSON на каждый запрос.
    """
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            """
            SELECT t.id, t.title, t.year, t.genre, t.rating, t.category, t.description,
                   t.poster, t.duration, t.seasons, t.added_at, t.cast_list, t.tags,
                   t.awards, t.stills, t.ai_summary, t.featured,
                   COALESCE(f.cnt, 0) AS likes
            FROM titles t
            LEFT JOIN (SELECT title_id, COUNT(*) AS cnt FROM favorites GROUP BY title_id) f
                   ON f.title_id = t.id
            ORDER BY lower(t.title)
            """
        )
    return [_title_dto(r) for r in rows]


def _json_list(value) -> list:
    if value in (None, "", b""):
        return []
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return []


def _title_dto(r) -> dict[str, Any]:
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
        "addedAt": r["added_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if r["added_at"]
        else "",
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


# ------------------------------- Статистика -------------------------------- #
#
# Срезы метрик для дашбордов админки и для выгрузки модели. Таблица своя:
# nnir_core — домен мозга, и он же её создаёт, чтобы не зависеть от миграций
# data (та ходит только в nnir_media). Храним по одному срезу на интервал,
# графики собираются из истории, а не из живых COUNT(*) на каждый запрос.

# Диапазон → (окно, размер корзины в секундах, подпись). Корзины считаем от
# эпохи: date_trunc не умеет «6 hours», а ровные часы/сутки нужны графику.
STATS_RANGES: dict[str, tuple[str, int, str]] = {
    "24h": ("24 hours", 3600, "1h"),
    "7d": ("7 days", 6 * 3600, "6h"),
    "30d": ("30 days", 24 * 3600, "1d"),
}


async def ensure_stats_schema() -> None:
    """Создать таблицу срезов. Идемпотентно, вызывается на старте и лениво."""
    async with (await pool()).acquire() as con:
        await con.execute(
            """
            CREATE TABLE IF NOT EXISTS stats_snapshots (
                id BIGSERIAL PRIMARY KEY,
                taken_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                users INT NOT NULL DEFAULT 0,
                admins INT NOT NULL DEFAULT 0,
                banned INT NOT NULL DEFAULT 0,
                titles INT NOT NULL DEFAULT 0,
                favorites INT NOT NULL DEFAULT 0,
                comments INT NOT NULL DEFAULT 0,
                watch INT NOT NULL DEFAULT 0,
                orders INT NOT NULL DEFAULT 0,
                active INT NOT NULL DEFAULT 0,
                pending INT NOT NULL DEFAULT 0,
                ready INT NOT NULL DEFAULT 0,
                errors INT NOT NULL DEFAULT 0,
                rejected INT NOT NULL DEFAULT 0,
                bytes BIGINT NOT NULL DEFAULT 0,
                jobs_queued INT NOT NULL DEFAULT 0,
                jobs_running INT NOT NULL DEFAULT 0,
                jobs_errors INT NOT NULL DEFAULT 0,
                new_users INT NOT NULL DEFAULT 0,
                new_titles INT NOT NULL DEFAULT 0,
                new_orders INT NOT NULL DEFAULT 0,
                activity JSONB NOT NULL DEFAULT '{}'::jsonb
            )
            """
        )
        await con.execute(
            "CREATE INDEX IF NOT EXISTS stats_snapshots_taken_idx ON stats_snapshots (taken_at DESC)"
        )


async def collect_snapshot(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Снять один срез счётчиков и записать его в историю.

    extra — то, что знает только data (объём папок, очередь ffmpeg); если data
    недоступна, срез всё равно пишется с нулями, а не теряется.
    """
    extra = extra or {}
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT
              (SELECT COUNT(*) FROM users) AS users,
              (SELECT COUNT(*) FROM users WHERE is_admin) AS admins,
              (SELECT COUNT(*) FROM users WHERE banned) AS banned,
              (SELECT COUNT(*) FROM titles) AS titles,
              (SELECT COUNT(*) FROM favorites) AS favorites,
              (SELECT COUNT(*) FROM comments) AS comments,
              (SELECT COUNT(*) FROM watch_progress) AS watch,
              (SELECT COUNT(*) FROM orders) AS orders,
              (SELECT COUNT(*) FROM orders WHERE status IN ('queued','downloading')) AS active,
              (SELECT COUNT(*) FROM orders WHERE status = 'pending_approval') AS pending,
              (SELECT COUNT(*) FROM orders WHERE status = 'ready') AS ready,
              (SELECT COUNT(*) FROM orders WHERE status = 'error') AS errors,
              (SELECT COUNT(*) FROM orders WHERE status = 'rejected') AS rejected,
              (SELECT COUNT(*) FROM users WHERE created_at > now() - interval '24 hours') AS new_users,
              (SELECT COUNT(*) FROM titles WHERE added_at > now() - interval '24 hours') AS new_titles,
              (SELECT COUNT(*) FROM orders WHERE created_at > now() - interval '24 hours') AS new_orders,
              (SELECT COALESCE(SUM(file_size), 0) FROM orders WHERE status = 'ready') AS ready_bytes
            """
        )
        activity_rows = await con.fetch(
            """
            SELECT type, COUNT(*) AS cnt FROM activity
            WHERE created_at > now() - interval '24 hours'
            GROUP BY type ORDER BY cnt DESC
            """
        )
        activity = {r["type"]: int(r["cnt"]) for r in activity_rows}
        values = {
            "users": int(row["users"]),
            "admins": int(row["admins"]),
            "banned": int(row["banned"]),
            "titles": int(row["titles"]),
            "favorites": int(row["favorites"]),
            "comments": int(row["comments"]),
            "watch": int(row["watch"]),
            "orders": int(row["orders"]),
            "active": int(row["active"]),
            "pending": int(row["pending"]),
            "ready": int(row["ready"]),
            "errors": int(row["errors"]),
            "rejected": int(row["rejected"]),
            "bytes": int(extra.get("bytes") or row["ready_bytes"] or 0),
            "jobs_queued": int(extra.get("jobsQueued") or 0),
            "jobs_running": int(extra.get("jobsRunning") or 0),
            "jobs_errors": int(extra.get("jobsErrors") or 0),
            "new_users": int(row["new_users"]),
            "new_titles": int(row["new_titles"]),
            "new_orders": int(row["new_orders"]),
            "activity": json.dumps(activity, ensure_ascii=False),
        }
        cols = ", ".join(values)
        # activity — jsonb: без явного каста Postgres увидит text и откажет.
        marks = ", ".join(
            f"${i}" + ("::jsonb" if col == "activity" else "")
            for i, col in enumerate(values, start=1)
        )
        await con.execute(
            f"INSERT INTO stats_snapshots ({cols}) VALUES ({marks})",
            *values.values(),
        )
    return _point_dto(
        {"taken_at": None, **{k: v for k, v in values.items() if k != "activity"},
         "activity": activity},
        taken_at_iso=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _point_dto(row, taken_at_iso: str | None = None) -> dict[str, Any]:
    """Строка среза → DTO для фронта и выгрузки (camelCase, как весь API)."""
    taken = taken_at_iso
    if taken is None and row.get("taken_at") is not None:
        taken = row["taken_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    activity = row.get("activity") or {}
    if isinstance(activity, str):
        try:
            activity = json.loads(activity)
        except (TypeError, ValueError):
            activity = {}
    return {
        "t": taken or "",
        "users": int(row.get("users") or 0),
        "admins": int(row.get("admins") or 0),
        "banned": int(row.get("banned") or 0),
        "titles": int(row.get("titles") or 0),
        "favorites": int(row.get("favorites") or 0),
        "comments": int(row.get("comments") or 0),
        "watch": int(row.get("watch") or 0),
        "orders": int(row.get("orders") or 0),
        "active": int(row.get("active") or 0),
        "pending": int(row.get("pending") or 0),
        "ready": int(row.get("ready") or 0),
        "errors": int(row.get("errors") or 0),
        "rejected": int(row.get("rejected") or 0),
        "bytes": int(row.get("bytes") or 0),
        "jobsQueued": int(row.get("jobs_queued") or 0),
        "jobsRunning": int(row.get("jobs_running") or 0),
        "jobsErrors": int(row.get("jobs_errors") or 0),
        "newUsers": int(row.get("new_users") or 0),
        "newTitles": int(row.get("new_titles") or 0),
        "newOrders": int(row.get("new_orders") or 0),
        "activity": activity if isinstance(activity, dict) else {},
    }


async def stats_history(range_name: str = "24h") -> tuple[str, str, list[dict[str, Any]]]:
    """История срезов, по одной точке на корзину (последний срез в корзине).

    Корзина — кратные секундам от эпохи: так 6-часовые и суточные окна
    получаются без date_trunc, который знает только одиночные единицы.
    """
    window, seconds, label = STATS_RANGES.get(range_name, STATS_RANGES["24h"])
    async with (await pool()).acquire() as con:
        rows = await con.fetch(
            """
            SELECT DISTINCT ON (bucket) bucket, *
            FROM (
                SELECT to_timestamp(
                           floor(
                               (extract(epoch FROM taken_at))::double precision
                               / $2::double precision
                           ) * $2::double precision
                       ) AS bucket, *
                FROM stats_snapshots
                WHERE taken_at > now() - $1::text::interval
            ) s
            ORDER BY bucket, taken_at DESC
            """,
            window,
            float(seconds),
        )
    return range_name, label, [_point_dto(dict(r)) for r in rows]


async def latest_snapshot() -> dict[str, Any] | None:
    async with (await pool()).acquire() as con:
        row = await con.fetchrow(
            "SELECT * FROM stats_snapshots ORDER BY taken_at DESC LIMIT 1"
        )
    return _point_dto(dict(row)) if row else None


async def prune_stats(retention_days: int) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            "DELETE FROM stats_snapshots WHERE taken_at < now() - ($1 || ' days')::interval",
            str(max(1, int(retention_days))),
        )
