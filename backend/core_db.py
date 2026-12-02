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
from datetime import timezone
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
