"""HTTP-клиент data-сервиса для «мозга».

Правило разделения: в Postgres ходит только data. Backend (этот сервис) знает
адрес data и общий секрет из окружения — больше о хранилище ничего. Благодаря
этому api можно поднять на другом сервере: никаких смонтированных папок и
локальных баз у него нет.

Все методы бросают DataError с текстом из ответа (`detail`), чтобы роуты могли
отдать ту же ошибку, что раньше отдавал FastAPI.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger("nnir.data")

BASE_URL = os.environ.get("NNIR_DATA_URL", "http://127.0.0.1:8100").rstrip("/")
TOKEN = os.environ.get("NNIR_DATA_TOKEN", "")
TIMEOUT = float(os.environ.get("NNIR_DATA_TIMEOUT", "60"))


class DataError(Exception):
    """Ошибка data-сервиса: текст и HTTP-статус для проброса наружу."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _request(method: str, path: str, payload: Any = None, *, timeout: float | None = None,
             headers: dict[str, str] | None = None) -> Any:
    url = f"{BASE_URL}{path}"
    data = None
    headers = {"Accept": "application/json", **(headers or {})}
    if TOKEN:
        headers["X-Data-Token"] = TOKEN
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()
        detail = ""
        try:
            detail = (json.loads(body or b"{}") or {}).get("detail", "")
        except json.JSONDecodeError:
            detail = body.decode("utf-8", "replace")[:200]
        raise DataError(detail or f"data: HTTP {e.code}", e.code) from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise DataError(f"data-сервис недоступен: {e}") from None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.decode("utf-8", "replace")


def alive() -> bool:
    """Отвечает ли data (для /api/health и понятной диагностики)."""
    try:
        _request("GET", "/internal/health", timeout=3)
        return True
    except DataError:
        return False


def me(token: str) -> dict | None:
    """Пользователь по токену сессии (валидация прав живёт в data)."""
    if not token:
        return None
    try:
        return _request("GET", "/api/auth/me", None, headers={"Authorization": "Bearer " + token})
    except DataError as e:
        if e.status in (401, 403):
            return None
        raise


def log_activity(user_id: str, kind: str, title_id: str, detail: str = "") -> None:
    _request("POST", "/internal/activity", {
        "userId": user_id, "type": kind, "titleId": title_id, "detail": detail,
    })


# ------------------------------- Каталог ---------------------------------- #


def titles() -> list[dict]:
    return _request("GET", "/internal/titles") or []


def title(title_id: str) -> dict | None:
    try:
        return _request("GET", f"/internal/titles/{urllib.parse.quote(title_id)}")
    except DataError as e:
        if e.status == 404:
            return None
        raise


def upsert_titles(items: list[dict]) -> int:
    """Пачка тайтлов: только переданные поля меняются (остальные не трогаются)."""
    if not items:
        return 0
    res = _request("POST", "/internal/titles", {"titles": items}) or {}
    return int(res.get("upserted") or 0)


def external_titles() -> list[dict]:
    return _request("GET", "/internal/external-titles") or []


def external_title(imdb_id: str) -> dict | None:
    try:
        return _request("GET", f"/internal/external-titles/{urllib.parse.quote(imdb_id)}")
    except DataError as e:
        if e.status == 404:
            return None
        raise


def put_external_title(imdb_id: str, omdb: dict, poster_local: str = "", source_query: str = "") -> None:
    _request("POST", "/internal/external-titles", {
        "imdbId": imdb_id, "omdb": omdb, "posterLocal": poster_local, "sourceQuery": source_query,
    })


# -------------------------------- Заказы ---------------------------------- #


def create_order(order: dict) -> dict:
    return _request("POST", "/internal/orders", order) or {}


def patch_order(order_id: str, patch: dict) -> dict:
    return _request("PATCH", f"/internal/orders/{urllib.parse.quote(order_id)}", patch) or {}


def order(order_id: str) -> dict | None:
    try:
        return _request("GET", f"/internal/orders/{urllib.parse.quote(order_id)}")
    except DataError as e:
        if e.status == 404:
            return None
        raise


def orders(*, status: str = "", user_id: str = "") -> list[dict]:
    query = {}
    if status:
        query["status"] = status
    if user_id:
        query["user_id"] = user_id
    suffix = ("?" + urllib.parse.urlencode(query)) if query else ""
    return _request("GET", f"/internal/orders{suffix}") or []


# ------------------------------- Артефакты -------------------------------- #


def fetch_asset(url: str, kind: str, owner: str, key: str) -> str:
    """Скачать картинку силами data и получить локальный путь (/media/...)."""
    if not url or not url.startswith("http"):
        return ""
    try:
        res = _request("POST", "/internal/assets/fetch", {
            "url": url, "kind": kind, "owner": owner, "key": key,
        }, timeout=90)
    except DataError as e:
        log.warning("не удалось скачать %s: %s", url, e.message)
        return ""
    return (res or {}).get("url") or ""


# ------------------------------- Торренты --------------------------------- #


def torrent_peek(magnet: str, timeout: int = 45) -> dict:
    return _request("POST", "/internal/torrent/peek", {"magnet": magnet, "timeout": timeout},
                    timeout=timeout + 20) or {}


def peek_get(magnet: str) -> dict | None:
    try:
        return _request("GET", "/internal/peek?" + urllib.parse.urlencode({"magnet": magnet}))
    except DataError as e:
        if e.status == 404:
            return None
        raise


def peek_put(magnet: str, peek: dict) -> None:
    _request("PUT", "/internal/peek", {"magnet": magnet, "peek": peek})


# ------------------------------- Наполнение -------------------------------- #


def seen_put(source: str, source_id: str, title_id: str = "", status: str = "seen", query: str = "") -> None:
    _request("POST", "/internal/discover/seen", {
        "source": source, "sourceId": source_id, "titleId": title_id, "status": status, "query": query,
    })


def seen_list(source: str) -> dict[str, str]:
    res = _request("GET", "/internal/discover/seen?" + urllib.parse.urlencode({"source": source})) or {}
    return res.get("seen") or {}


def seen_stats() -> dict[str, dict[str, int]]:
    res = _request("GET", "/internal/discover/seen") or {}
    return res.get("bySource") or {}


def run_start() -> int:
    res = _request("POST", "/internal/discover/runs", {}) or {}
    return int(res.get("id") or 0)


def run_update(run_id: int, *, queries: int, found: int, added: int, skipped: int,
               errors: str = "", finished_at: str = "") -> None:
    _request("PATCH", f"/internal/discover/runs/{run_id}", {
        "queries": queries, "found": found, "added": added, "skipped": skipped,
        "errors": errors, "finishedAt": finished_at,
    })


def runs(limit: int = 10) -> list[dict]:
    return _request("GET", f"/internal/discover/runs?limit={int(limit)}") or []


def stats() -> dict:
    """Сводка data: объём папок заказов и состояние очереди работ."""
    return _request("GET", "/internal/stats") or {}


def tasks(ids: list[str]) -> list[dict]:
    """Состояние задач из nnir_media: статус, прогресс, файлы."""
    if not ids:
        return []
    q = urllib.parse.quote(",".join(ids))
    return _request("GET", f"/internal/tasks?ids={q}") or []


def delete_task(order_id: str) -> None:
    """Снять задачу в data: файлы и папку удаляет он сам."""
    _request("DELETE", f"/internal/tasks/{urllib.parse.quote(order_id)}")
