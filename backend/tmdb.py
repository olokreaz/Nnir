"""TMDB (themoviedb.org) — основной источник метаданных каталога.

Почему первым: один и тот же API отдаёт кино, сериалы и аниме, умеет русские
названия и описания (`language=ru-RU`), постеры нужного размера, оценки, жанры,
дату выхода и IMDb id. OMDB ищет только по английским названиям и для «Кухни»,
«Интернов» и «Универа» пуст, а у Кинопоиска лимит 500 запросов в сутки.

Ключи (оба в secrets.env вне репозитория, в контейнер — через env_file):
    NNIR_TMDB_TOKEN — v4 Read Access Token (JWT), уходит в Authorization: Bearer;
    NNIR_TMDB_KEY   — v3 API key, если токена нет — уходит в ?api_key=.
Токен приоритетнее: он не попадает в URL и не светится в логах прокси.

Документация: https://developer.themoviedb.org/reference/intro/getting-started
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request

API = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p"
TIMEOUT_S = 15

_PARENS = re.compile(r"\s*\([^)]*\)\s*$")
_PUNCT = re.compile(r"[«»\"'.,:;!?]")
_YEAR = re.compile(r"\b(19|20)\d{2}\b")

# Жанры TMDB в ru-RU приходят текстом, но в ответе есть только id —
# словарь нужен, если язык ответа английский (или жанры пришли кодами).
GENRES_EN = {
    28: "боевик", 12: "приключения", 16: "анимация", 35: "комедия",
    80: "криминал", 99: "документальный", 18: "драма", 10751: "семейный",
    14: "фэнтези", 36: "история", 27: "ужасы", 10402: "музыка",
    9648: "детектив", 10749: "мелодрама", 878: "фантастика",
    10770: "телефильм", 53: "триллер", 10752: "военный", 37: "вестерн",
    # сериальные
    10759: "боевик и приключения", 10762: "детское", 10763: "новости",
    10764: "реалити", 10765: "фантастика и фэнтези", 10766: "мыло",
    10767: "ток-шоу", 10768: "война и политика",
}


def token() -> str:
    return os.environ.get("NNIR_TMDB_TOKEN", "").strip()


def api_key() -> str:
    return os.environ.get("NNIR_TMDB_KEY", "").strip()


def available() -> bool:
    return bool(token() or api_key())


def _get(path: str, params: dict | None = None) -> dict | None:
    """GET к TMDB. Токен — заголовком, ключ v3 — параметром (если токена нет)."""
    query = dict(params or {})
    headers = {"Accept": "application/json", "User-Agent": "NNIR/0.1 (student project)"}
    if token():
        headers["Authorization"] = f"Bearer {token()}"
    elif api_key():
        query["api_key"] = api_key()
    else:
        return None

    url = API + path
    if query:
        url += "?" + urllib.parse.urlencode(query)

    req = urllib.request.Request(url, headers=headers)
    # Один повтор: при бурсте запросов TMDB иногда отвечает 429/таймаутом.
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            if attempt == 2:
                return None
            time.sleep(1.5)
    return None


def _norm(value: str) -> str:
    v = unicodedata.normalize("NFKC", value or "")
    v = _PARENS.sub("", v.strip())
    v = _PUNCT.sub(" ", v)
    return " ".join(v.lower().replace("ё", "е").split())


def _year_of(item: dict) -> int | None:
    raw = item.get("release_date") or item.get("first_air_date") or ""
    m = _YEAR.search(raw)
    return int(m.group(0)) if m else None


def search(query: str, year: int | None = None) -> list[dict]:
    """Поиск по названию (кино + сериалы + люди, людей отфильтровываем)."""
    if not query:
        return []
    params = {"query": query, "language": "ru-RU", "include_adult": "false"}
    if year:
        params["year"] = str(year)
    data = _get("/search/multi", params) or {}
    items = [r for r in (data.get("results") or []) if r.get("media_type") in ("movie", "tv")]
    if not items and year:
        # Год в multi-поиске режет выдачу (у сериалов он в first_air_date) — повторяем без него.
        return search(query)
    return items


def best_match(items: list[dict], title: str, year: int | None = None) -> dict | None:
    """Выбрать тот же тайтл: точное имя (ru/original), иначе — с тем же годом.

    Без этой проверки поиск «Универ» отдаёт «Универ. Новая общага», а «Кухня» —
    документалку про рестораны.
    """
    wanted = _norm(title)
    exact = [i for i in items if wanted in {_norm(i.get("name") or ""), _norm(i.get("title") or ""),
                                           _norm(i.get("original_name") or ""), _norm(i.get("original_title") or "")}]
    pool = exact or items
    if year:
        same_year = [i for i in pool if _year_of(i) and abs((_year_of(i) or 0) - year) <= 1]
        if same_year:
            pool = same_year
    if not pool:
        return None
    # При равенстве названий берём самый популярный: у TMDB это порядок выдачи.
    return sorted(pool, key=lambda i: i.get("popularity") or 0, reverse=True)[0]


def details(media_type: str, tmdb_id: int | str) -> dict | None:
    """Полная карточка: описание, жанры, оценки, актёры, IMDb id, число сезонов."""
    if not media_type or not tmdb_id:
        return None
    return _get(f"/{media_type}/{tmdb_id}", {
        "language": "ru-RU",
        "append_to_response": "credits,external_ids",
    })


def poster_url(path: str, size: str = "w500") -> str:
    return f"{IMAGE_BASE}/{size}{path}" if path else ""


def request(path: str, params: dict | None = None) -> dict | None:
    """Публичный GET к TMDB (используется ночным наполнением каталога)."""
    return _get(path, params)


def to_title(item: dict, media_type: str, poster_local: str = "") -> dict:
    """Карточка TMDB → поля модели Title, которые обновляются в БД."""
    genres = [g.get("name", "") for g in (item.get("genres") or []) if g.get("name")]
    if not genres:
        genres = [GENRES_EN[g] for g in (item.get("genre_ids") or []) if g in GENRES_EN]

    votes = item.get("vote_average") or 0
    try:
        rating = round(float(votes), 1)
    except (TypeError, ValueError):
        rating = 0.0

    cast = [c.get("name", "") for c in ((item.get("credits") or {}).get("cast") or [])][:6]
    ext = item.get("external_ids") or {}

    is_tv = media_type == "tv"
    runtime = None
    if is_tv:
        lengths = item.get("episode_run_time") or []
        runtime = lengths[0] if lengths else None
    else:
        runtime = item.get("runtime")

    return {
        "tmdbId": item.get("id"),
        "mediaType": media_type,
        "title": item.get("name") or item.get("title") or "",
        "original_title": item.get("original_name") or item.get("original_title") or "",
        "year": _year_of(item),
        "rating": rating,
        "votes": item.get("vote_count") or 0,
        "description": (item.get("overview") or "").strip(),
        "genre": genres[0] if genres else "",
        "tags": genres[:6],
        "cast": cast,
        "poster": poster_local or poster_url(item.get("poster_path") or ""),
        "imdb_id": ext.get("imdb_id") or "",
        "seasons": item.get("number_of_seasons") if is_tv else None,
        "duration": runtime,
        "countries": [c.get("iso_3166_1") for c in (item.get("production_countries") or [])],
        "language": item.get("original_language") or "",
    }


def looks_like_anime(data: dict) -> bool:
    """Аниме по данным TMDB: анимация + японский оригинал."""
    genres = " ".join(data.get("tags") or []).lower()
    return ("анимац" in genres or "animation" in genres) and data.get("language") == "ja"
