"""Kinopoisk Unofficial API — данные Кинопоиска для российских фильмов и сериалов.

Зачем: OMDB ищет по английским названиям, оценок Кинопоиска не знает, а для
части российских тайтлов («Кухня», «Интерны», «Универ») не находит ничего или
отдаёт битые ссылки на постеры. Кинопоиск закрывает это одним запросом:
русское название, описание, жанры, постер, оценка КП и число голосов.

Ключ: переменная окружения NNIR_KP_KEY (кладётся в backend/omdb.env — файл в
.gitignore). Передаётся заголовком X-API-KEY.
Лимит нового аккаунта: 500 запросов в сутки — на каталог из десятков тайтлов
хватает с запасом (один запрос на тайтл при обогащении).

Документация: https://kinopoiskapiunofficial.tech/documentation/api/
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request

API = "https://kinopoiskapiunofficial.tech/api"
TIMEOUT_S = 15
_PARENS = re.compile(r"\s*\([^)]*\)\s*$")
_PUNCT = re.compile(r"[«»\"'.,:;!?]")


def api_key() -> str:
    """Ключ читаем на каждом вызове: app.py подгружает omdb.env после импортов."""
    return os.environ.get("NNIR_KP_KEY", "").strip()


def available() -> bool:
    return bool(api_key())


def _get(path: str, params: dict | None = None) -> dict | None:
    key = api_key()
    if not key:
        return None
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-API-KEY": key, "User-Agent": "NNIR/0.1"})
    # Один повтор: при бурсте запросов API иногда не отвечает за таймаут.
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            if attempt == 2:
                return None
            time.sleep(1.5)
    return None


def search_sync(query: str, page: int = 1) -> list[dict]:
    """Поиск по названию. Возвращает фильмы и сериалы (структура Кинопоиска)."""
    if not query:
        return []
    data = _get("/v2.1/films/search-by-keyword", {"keyword": query, "page": page})
    films = (data or {}).get("films") or []
    return [f for f in films if isinstance(f, dict)]


def films_page(page: int = 1, genres: str = "", order: str = "NUM_VOTE",
               rating_from: str = "", year_from: str = "", year_to: str = "",
               type_: str = "ALL", keyword: str = "") -> list[dict]:
    """Страница каталога Кинопоиска с фильтрами (для ночного наполнения).

    Эндпоинт: GET /v2.2/films — жанры, тип (FILM/TV_SERIES/ALL), рейтинг,
    годы, сортировка, пагинация. Возвращает items[] в формате поиска.
    """
    params: dict[str, str] = {"page": str(page), "order": order, "type": type_}
    if genres:
        params["genres"] = genres
    if rating_from:
        params["ratingFrom"] = rating_from
    if year_from:
        params["yearFrom"] = year_from
    if year_to:
        params["yearTo"] = year_to
    if keyword:
        params["keyword"] = keyword
    data = _get("/v2.2/films", params)
    items = (data or {}).get("items") or []
    return [i for i in items if isinstance(i, dict)]


def film_sync(film_id: int | str | None) -> dict | None:
    """Полная карточка фильма (нужна, когда в выдаче нет описания/жанров)."""
    if not film_id:
        return None
    return _get(f"/v2.2/films/{film_id}")


def _norm(value: str) -> str:
    v = _PARENS.sub("", (value or "").strip())
    v = _PUNCT.sub(" ", v)
    return " ".join(v.lower().replace("ё", "е").split())


def best_match(films: list[dict], title: str) -> dict | None:
    """Выбрать из выдачи тот же тайтл: точное имяRu/имяEn, иначе первый фильм/сериал.

    Без этой проверки поиск «Универ» легко отдаёт «Универ. Новая общага» или
    документалку с похожим названием.
    """
    wanted = _norm(title)
    for film in films:
        names = {_norm(film.get("nameRu") or ""), _norm(film.get("nameEn") or "")}
        if wanted and wanted in names:
            return film
    # Точного совпадения нет — берём первый игровой тайтл (не «FILM_DISTRIBUTION»).
    for film in films:
        if film.get("type") in {"FILM", "TV_SERIES", "MINI_SERIES", "TV_SHOW", "VIDEO"}:
            return film
    return films[0] if films else None


def to_title(film: dict, poster_local: str = "") -> dict:
    """Ответ Кинопоиска → поля модели Title, которые мы обновляем в БД."""
    genres = [g.get("genre", "") for g in (film.get("genres") or []) if g.get("genre")]
    try:
        rating = round(float(film.get("rating") or 0), 1)
    except (TypeError, ValueError):
        rating = 0.0
    return {
        "filmId": film.get("filmId"),
        "title": film.get("nameRu") or film.get("nameEn") or "",
        "year": film.get("year"),
        "rating": rating,
        "description": (film.get("description") or "").strip(),
        "genre": (genres[0] if genres else ""),
        "tags": genres[:6],
        "poster": poster_local or film.get("posterUrl") or film.get("posterUrlPreview") or "",
        "votes": film.get("ratingVoteCount") or 0,
        "type": film.get("type") or "",
    }
