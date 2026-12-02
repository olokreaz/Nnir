"""Прямой доступ мозга к своей базе nnir_core.

Шаг 4 разделения (docs/ARCH-SPLIT.md): избранное, комментарии, прогресс и лента
переезжают из data в мозг. Пока здесь только эти таблицы — заказы, авторизация
и модерация продолжают обслуживаться data, поэтому чужих записей не трогаем.

Почему пул, а не «по соединению на запрос»: это тот же Postgres, что у data, но
логически своя база; короткий пул на процесс убирает накладные расходы на connect
внутри одного запроса.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import asyncpg

log = logging.getLogger("nnir.core")

# Отдельная база мозга. Пусто — значит переезд не включён: эндпоинты вернут 503,
# чтобы не отдавать молча пустые данные.
CORE_DSN = os.getenv("NNIR_CORE_DB_URL", "")

_pool: asyncpg.Pool | None = None


def available() -> bool:
    return bool(CORE_DSN)


async def pool() -> asyncpg.Pool:
    global _pool
    if not CORE_DSN:
        raise RuntimeError("NNIR_CORE_DB_URL не задан")
    if _pool is None:
        _pool = await asyncpg.create_pool(
            dsn=CORE_DSN, min_size=1, max_size=8, command_timeout=10
        )
        log.info("nnir_core: пул соединений создан")
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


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
