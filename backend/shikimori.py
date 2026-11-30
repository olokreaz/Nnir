"""Shikimori API — русскоязычная база аниме (shikimori.one).

Почему он нужен рядом с OMDB: OMDB/IMDb слабо покрывают аниме (нет русских
названий, описаний, часто нет постеров), а Shikimori даёт русские названия,
русские описания, жанры, оценки, постеры и все сезоны/части сериала.
Используется как ВТОРОЙ источник: OMDB — для кино/сериалов, Shikimori —
для аниме-запросов и обогащения тайтлов категории anime.

API: https://shikimori.one/api/doc — без ключа, вежливый rate limit
(не чаще ~1 запроса в 0.5 с; соблюдаем паузами).
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SHIKIMORI_API = "https://shikimori.one/api"
SHIKIMORI_CDN = "https://shikimori.one"
TIMEOUT_S = 12
UA = {"User-Agent": "NNIR/0.1 (student project; contact: olokreaz2005@ya.ru)"}


def _http(url: str) -> dict | list | None:
    """GET с таймаутом и user-agent (Shikimori вежлив к названным клиентам)."""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def search_sync(query: str, limit: int = 12) -> list[dict]:
    """Поиск аниме по названию (понимает и русские, и японские, и латиницу).
    limit=12: чтобы сериал с несколькими сезонами/частями попадал в выдачу
    целиком («Реинкарнация безработного» = 3 сезона × 2 части + спешелы — 8 штук)."""
    url = f"{SHIKIMORI_API}/animes?search={urllib.parse.quote(query)}&limit={limit}"
    data = _http(url)
    return data if isinstance(data, list) else []


def title_sync(shiki_id: int) -> dict | None:
    """Полные данные одного аниме (описание, жанры, постер, оценки)."""
    data = _http(f"{SHIKIMORI_API}/animes/{shiki_id}")
    return data if isinstance(data, dict) else None


def animes_page(page: int = 1, order: str = "popularity", kind: str = "tv",
                limit: int = 50, genre: str = "", season: str = "") -> list[dict]:
    """Страница каталога аниме с фильтрами (для ночного наполнения).

    order: popularity | ranked | name; kind: tv | movie | ova | ona.
    Эндпоинт: GET /api/animes?order=…&kind=…&page=…&limit=…
    """
    params = {"page": page, "limit": limit, "order": order, "kind": kind}
    if genre:
        params["genre"] = genre
    if season:
        params["season"] = season
    url = f"{SHIKIMORI_API}/animes?" + urllib.parse.urlencode(params)
    data = _http(url)
    return [a for a in (data or []) if isinstance(a, dict)] if isinstance(data, list) else []


def _poster_url(anime: dict) -> str:
    """Абсолютный URL постера (API отдаёт относительный путь)."""
    img = (anime.get("image") or {}).get("original", "")
    return (SHIKIMORI_CDN + img) if img.startswith("/") else img


def _first_year(aired_on: str | None) -> int:
    if not aired_on:
        return 0
    try:
        return int(aired_on[:4])
    except (TypeError, ValueError):
        return 0


def _strip_bbcode(text: str) -> str:
    """Shikimori отдаёт описания в bbcode ([character=123]Имя[/character], [b]…)
    и вики-ссылках ([[Синигами]]) — режем теги, чтобы в карточке был чистый текст."""
    if not text:
        return ""
    import re as _re
    text = _re.sub(r"\[\[[^\]\]]+\]\]", "", text)  # [[вики-ссылка]]
    return _re.sub(r"\[/?[a-zA-Z0-9_=.#-]+\]", "", text).strip()


def to_title(anime: dict, poster_local: str = "") -> dict:
    """Сырое аниме Shikimori → модель Title фронта (id=shi<id>).

    Внешние тайтлы живут в external_titles под ключом 'shi<id>' — не пересекается
    с IMDb id ('tt...'). category=anime, чтобы фронт показывала её как аниме.
    """
    desc = _strip_bbcode(anime.get("description") or "")
    if anime.get("description_ru"):
        desc = _strip_bbcode(anime["description_ru"])
    if desc == "N/A":
        desc = ""
    try:
        rating = round(float(anime.get("score") or 0), 1)
    except (TypeError, ValueError):
        rating = 0.0
    genres = [g.get("russian") or g.get("name", "") for g in (anime.get("genres") or [])]
    # Демографические метки Shikimori (Сёнен/Сёдзё/…) — не жанр для лент:
    # в genre берём первый настоящий жанр, а всю метку оставляем в tags.
    demographic = {"сёнен", "сёдзё", "сэйнэн", "дзёсэй", "кодомо", "детское"}
    real_genres = [g for g in genres if g.lower() not in demographic]
    primary_genre = (real_genres or genres or ["аниме"])[0]
    return {
        "id": f"shi{anime.get('id', '')}",
        "title": anime.get("russian") or anime.get("name") or "Без названия",
        "year": _first_year(anime.get("aired_on")),
        "genre": primary_genre,
        "rating": rating,
        "category": "anime",
        "description": desc,
        "poster": poster_local or _poster_url(anime),
        "likes": 0,
        "addedAt": datetime.now(timezone.utc).isoformat(),
        "cast": [],
        "duration": 0,
        "season": f"S{(anime.get('season') or '')}".strip(),
        "tags": genres[:6],
        "kind": anime.get("kind", ""),
        "episodes": anime.get("episodes", 0),
    }


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
