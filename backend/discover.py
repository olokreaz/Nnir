"""Ночное авто-наполнение каталога: поисковые запросы по всем внешним API.

Модуль только ищет и нормализует: он не пишет в БД. Вставку, дедупликацию,
скачивание постеров и обогащение делает app.py (`run_discovery`).

Каждый запрос — это описание «что искать»: источник, эндпоинт, фильтры
(жанр, тип, год, рейтинг, сортировка) и сколько страниц листать. Список
`QUERIES` намеренно разный: комедии 90-х, современные драмы, фантастика,
аниме-фильмы, русские сериалы, аниме-сериалы, классика OMDB. За ночь
обходится весь список — получается «около десяти разнообразных поисков».

Эндпоинты, на которых всё держится:
    TMDB       GET /discover/{movie|tv}   — фильтры + пагинация (page, 20/стр.)
               GET /movie|tv/{id}         — карточка (используется в app.py)
    Kinopoisk  GET /v2.2/films            — genres, order, ratingFrom, yearFrom/To
    Shikimori  GET /animes                — order, kind, genre, page, limit
    OMDB       GET /?s=…&type=movie|series&page=N — поиск по слову (без фильтров)
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request

import kinopoisk as KP
import shikimori as SHIKI
import tmdb as TMDB

OMDB_API = "https://www.omdbapi.com/"
TIMEOUT_S = 15

# ---------------------------------------------------------------------------
#  Запросы. Каждый словарь — один «поиск» за ночь.
#  page_from задаёт сдвиг по страницам: каталог растёт постепенно, а не
#  перезаписывает одни и те же топы каждый раз.
# ---------------------------------------------------------------------------

QUERIES: list[dict] = [
    {
        "source": "tmdb", "name": "комедии 1990–2005",
        "media_type": "movie", "pages": 2,
        "params": {
            "with_genres": "35",
            "vote_average.gte": "7.0", "vote_count.gte": "300",
            "primary_release_date.gte": "1990-01-01",
            "primary_release_date.lte": "2005-12-31",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "драмы 2010+",
        "media_type": "movie", "pages": 2,
        "params": {
            "with_genres": "18",
            "vote_average.gte": "7.5", "vote_count.gte": "1000",
            "primary_release_date.gte": "2010-01-01",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "фантастика 2000–2020",
        "media_type": "movie", "pages": 2,
        "params": {
            "with_genres": "878",
            "vote_average.gte": "6.5", "vote_count.gte": "500",
            "primary_release_date.gte": "2000-01-01",
            "primary_release_date.lte": "2020-12-31",
            "sort_by": "vote_count.desc",
        },
    },
    {
        "source": "tmdb", "name": "триллеры и детективы 1995–2015",
        "media_type": "movie", "pages": 2,
        "params": {
            "with_genres": "53,9648",
            "vote_average.gte": "7.0", "vote_count.gte": "400",
            "primary_release_date.gte": "1995-01-01",
            "primary_release_date.lte": "2015-12-31",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "аниме-фильмы",
        "media_type": "movie", "pages": 2, "category": "anime",
        "params": {
            "with_genres": "16", "with_original_language": "ja",
            "vote_average.gte": "7.0", "vote_count.gte": "200",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "сериалы-комедии 2015+",
        "media_type": "tv", "pages": 2,
        "params": {
            "with_genres": "35",
            "vote_average.gte": "7.0", "vote_count.gte": "200",
            "first_air_date.gte": "2015-01-01",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "детективные сериалы 2005–2020",
        "media_type": "tv", "pages": 2,
        "params": {
            "with_genres": "9648,80",
            "vote_average.gte": "7.5", "vote_count.gte": "300",
            "first_air_date.gte": "2005-01-01",
            "first_air_date.lte": "2020-12-31",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "tmdb", "name": "русские сериалы 2010+",
        "media_type": "tv", "pages": 2, "category": "rus",
        "params": {
            "with_original_language": "ru",
            "vote_average.gte": "6.5", "vote_count.gte": "50",
            "first_air_date.gte": "2010-01-01",
            "sort_by": "popularity.desc",
        },
    },
    {
        "source": "kinopoisk", "name": "Кинопоиск: комедии с рейтингом 7+",
        "pages": 2,
        "params": {
            "genres": "13",              # комедия
            "order": "NUM_VOTE", "type": "ALL",
            "ratingFrom": "7", "yearFrom": "2000",
        },
    },
    {
        "source": "kinopoisk", "name": "Кинопоиск: драмы 8+",
        "pages": 2,
        "params": {
            "genres": "2",               # драма
            "order": "NUM_VOTE", "type": "ALL",
            "ratingFrom": "8", "yearFrom": "2010",
        },
    },
    {
        "source": "shikimori", "name": "аниме-сериалы по популярности",
        "pages": 2,
        "params": {"order": "popularity", "kind": "tv", "limit": 50},
    },
    {
        "source": "shikimori", "name": "аниме-фильмы по оценке",
        "pages": 2,
        "params": {"order": "ranked", "kind": "movie", "limit": 50},
    },
    {
        "source": "omdb", "name": "OMDB: классика по слову",
        "pages": 2,
        "params": {"s": "classic", "type": "movie"},
    },
]


def _omdb_key() -> str:
    return os.environ.get("NNIR_OMDB_KEY", "").strip()


def _omdb_search(keyword: str, kind: str, page: int) -> list[dict]:
    key = _omdb_key()
    if not key:
        return []
    url = OMDB_API + "?" + urllib.parse.urlencode({"s": keyword, "type": kind, "page": page, "apikey": key})
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return []
    if data.get("Response") != "True":
        return []
    return data.get("Search") or []


# ---------------------------------------------------------------------------
#  Нормализация: каждый источник → одинаковый словарь кандидата
# ---------------------------------------------------------------------------

def _tmdb_candidates(query: dict, page: int) -> list[dict]:
    media_type = query.get("media_type") or "movie"
    params = dict(query.get("params") or {})
    params.update({"language": "ru-RU", "page": page, "include_adult": "false"})
    data = TMDB.request(f"/discover/{media_type}", params) or {}
    out = []
    for item in data.get("results") or []:
        data_t = TMDB.to_title(item, media_type)
        category = query.get("category") or ("series" if media_type == "tv" else "classic")
        if media_type == "tv" and data_t.get("language") == "ru":
            category = "rus"
        out.append({
            "source": "tmdb",
            "source_id": str(item.get("id") or ""),
            "title": data_t["title"],
            "original_title": data_t.get("original_title", ""),
            "year": data_t.get("year") or 0,
            "rating": data_t.get("rating") or 0.0,
            "votes": data_t.get("votes") or 0,
            "genre": data_t.get("genre") or "",
            "tags": data_t.get("tags") or [],
            "description": data_t.get("description") or "",
            "poster_url": TMDB.poster_url(item.get("poster_path") or ""),
            "category": category,
            "kind": media_type,
            "seasons": data_t.get("seasons"),
            "duration": data_t.get("duration"),
            "cast": data_t.get("cast") or [],
            "imdb_id": data_t.get("imdb_id") or "",
            "query": query["name"],
        })
    return out


def _kp_candidates(query: dict, page: int) -> list[dict]:
    params = dict(query.get("params") or {})
    # Ключи в QUERIES — как у HTTP-эндпоинта (ratingFrom/yearFrom), а функция
    # принимает snake_case: раньше из-за этого TypeError глотался в fetch(),
    # и Кинопоиск молча не давал ни одного кандидата.
    films = KP.films_page(
        page=page,
        genres=str(params.get("genres", "")),
        order=str(params.get("order", "NUM_VOTE")),
        rating_from=str(params.get("ratingFrom", "")),
        year_from=str(params.get("yearFrom", "")),
        year_to=str(params.get("yearTo", "")),
        type_=str(params.get("type", "ALL")),
    )
    out = []
    for film in films:
        # Кинопоиск любит отдавать свежий малоизвестный контент с высоким
        # рейтингом по десятку голосов — такой не пускаем в каталог.
        if (film.get("ratingKinopoiskVoteCount") or 0) < 300:
            continue
        t = KP.to_title(film)
        categories = {c.get("country") for c in (film.get("countries") or [])}
        is_series = (film.get("type") or "").startswith(("TV", "MINI"))
        category = "rus" if "Россия" in categories else ("series" if is_series else "classic")
        out.append({
            "source": "kinopoisk",
            "source_id": str(film.get("filmId") or film.get("kinopoiskId") or ""),
            "title": t["title"],
            "original_title": film.get("nameOriginal") or "",
            "year": t.get("year") or 0,
            "rating": t.get("rating") or 0.0,
            "votes": t.get("votes") or 0,
            "genre": t.get("genre") or "",
            "tags": t.get("tags") or [],
            "description": t.get("description") or "",
            "poster_url": t.get("poster") or "",
            "category": category,
            "kind": "tv" if is_series else "movie",
            "seasons": None,
            "duration": None,
            "cast": [],
            "imdb_id": "",
            "query": query["name"],
        })
    return out


def _shiki_candidates(query: dict, page: int) -> list[dict]:
    params = dict(query.get("params") or {})
    animes = SHIKI.animes_page(page=page, **params)
    out = []
    for anime in animes:
        t = SHIKI.to_title(anime)
        out.append({
            "source": "shikimori",
            "source_id": str(anime.get("id") or ""),
            "title": t["title"],
            "original_title": anime.get("name") or "",
            "year": t.get("year") or 0,
            "rating": t.get("rating") or 0.0,
            # В выдаче Shikimori числа голосов нет — рейтинг остаётся без веса,
            # но фильтр «rating >= X» и так задан в самом запросе (order=ranked).
            "votes": 0,
            "genre": t.get("genre") or "",
            "tags": t.get("tags") or [],
            "description": t.get("description") or "",
            "poster_url": t.get("poster") or "",
            "category": "anime",
            "kind": "anime",
            "seasons": None,
            "duration": None,
            "cast": [],
            "imdb_id": "",
            "query": query["name"],
        })
    return out


_OMDB_NOISE = re.compile(r"documentary|albums|concert|making of|live at|behind the scenes|interview", re.I)


def _omdb_candidates(query: dict, page: int) -> list[dict]:
    params = query.get("params") or {}
    items = _omdb_search(params.get("s", ""), params.get("type", "movie"), page)
    out = []
    for item in items:
        year = 0
        head = (item.get("Year") or "")[:4]
        if head.isdigit():
            year = int(head)
        # У OMDB нет каталога с фильтрами — только поиск по слову, и в выдачу
        # лезут документалки/концерты. Отсеиваем их и слишком старое.
        if year and year < 1970:
            continue
        if _OMDB_NOISE.search(item.get("Title") or ""):
            continue
        out.append({
            "source": "omdb",
            "source_id": item.get("imdbID") or "",
            "title": item.get("Title") or "",
            "original_title": "",
            "year": year,
            "rating": 0.0,
            "votes": 0,
            "genre": "",
            "tags": [],
            "description": "",
            "poster_url": "" if (item.get("Poster") or "N/A") == "N/A" else item.get("Poster") or "",
            "category": "series" if item.get("Type") == "series" else "classic",
            "kind": item.get("Type") or "movie",
            "seasons": None,
            "duration": None,
            "cast": [],
            "imdb_id": item.get("imdbID") or "",
            "query": query["name"],
        })
    return out


_FETCHERS = {
    "tmdb": _tmdb_candidates,
    "kinopoisk": _kp_candidates,
    "shikimori": _shiki_candidates,
    "omdb": _omdb_candidates,
}


def available_queries() -> list[dict]:
    """Только те запросы, для которых есть ключ/источник."""
    out = []
    for q in QUERIES:
        if q["source"] == "tmdb" and not TMDB.available():
            continue
        if q["source"] == "kinopoisk" and not KP.available():
            continue
        if q["source"] == "omdb" and not _omdb_key():
            continue
        out.append(q)
    return out


def fetch(query: dict, page_from: int = 1) -> list[dict]:
    """Страницы одного запроса → список кандидатов (с пагинацией).

    Ошибку страницы не глотаем: если не удалось получить ничего, пробрасываем
    её наверх — в журнал прогона попадёт причина, а не «0 результатов».
    """
    fetcher = _FETCHERS.get(query["source"])
    if fetcher is None:
        return []
    out: list[dict] = []
    errors: list[Exception] = []
    pages = int(query.get("pages") or 1)
    for offset in range(pages):
        page = page_from + offset
        try:
            out.extend(fetcher(query, page))
        except Exception as exc:
            errors.append(exc)
    if not out and errors:
        raise errors[0]
    return out
