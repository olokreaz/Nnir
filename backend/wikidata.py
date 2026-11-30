"""Русское название → IMDb id, без ключа и оплаты.

Зачем: OMDB ищет по английскому названию, и «Кухня», «Интерны», «Универ»
для него не находятся — каталог оставался с плейсхолдером.

Цепочка (все источники открытые, без регистрации):
    русское название
      → поиск статьи в ru.wikipedia («<название> сериал» / «<название> фильм»)
      → pageprops.wikibase_item (Q-id)
      → Wikidata P345 (IMDb id)
      → OMDB по ?i=tt…  (уже в app.py)

Почему через Википедию, а не поиском по меткам Wikidata: в Wikidata «Универ»
и «Кухня» — это ещё и ВУЗы/кухни, и wbsearchentities возвращает их первыми.
Поиск по Википедии учитывает контекст («сериал», «фильм») и сразу попадает
в статью с нужным Q-id. Поиск по меткам остаётся запасным вариантом.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

WIKI_API = "https://ru.wikipedia.org/w/api.php"
WD_API = "https://www.wikidata.org/w/api.php"
UA = {"User-Agent": "NNIR/0.1 (student project; contact: olokreaz2005@ya.ru)"}
TIMEOUT_S = 12

# Демографические уточнения, которые добавляем к названию в поиске.
HINTS = ("сериал", "фильм")
_PARENS = re.compile(r"\s*\([^)]*\)\s*$")
_PUNCT = re.compile(r"[«»\"'.,:;!?]")


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode("utf-8"))


def _norm(value: str) -> str:
    """Нормализация названия: регистр, ё→е, кавычки, скобочные уточнения."""
    v = _PARENS.sub("", (value or "").strip())
    v = _PUNCT.sub(" ", v)
    return " ".join(v.lower().replace("ё", "е").split())


def _wiki_search(query: str, limit: int = 3) -> list[str]:
    """Полнотекстовый поиск по ru.wikipedia — возвращает названия статей."""
    url = (
        f"{WIKI_API}?action=query&list=search&format=json&srlimit={limit}"
        f"&srsearch={urllib.parse.quote(query)}"
    )
    try:
        data = _get(url)
    except Exception:
        return []
    return [r["title"] for r in (data.get("query", {}).get("search") or []) if r.get("title")]


def _page_qid(page_title: str) -> str:
    """Название статьи → Q-id Wikidata (через pageprops)."""
    url = (
        f"{WIKI_API}?action=query&prop=pageprops&format=json"
        f"&titles={urllib.parse.quote(page_title)}"
    )
    try:
        data = _get(url)
    except Exception:
        return ""
    for page in (data.get("query", {}).get("pages") or {}).values():
        qid = (page.get("pageprops") or {}).get("wikibase_item") or ""
        if qid:
            return qid
    return ""


def _imdb_of(qid: str) -> str:
    """Q-id → P345 (IMDb id) или ''."""
    if not qid:
        return ""
    url = f"{WD_API}?action=wbgetentities&format=json&props=claims&ids={qid}"
    try:
        data = _get(url)
    except Exception:
        return ""
    ent = (data.get("entities") or {}).get(qid) or {}
    for claim in (ent.get("claims", {}).get("P345") or []):
        value = (claim.get("mainsnak", {}).get("datavalue") or {}).get("value")
        if isinstance(value, str) and value.startswith("tt"):
            return value
    return ""


def _search_labels(title: str, limit: int = 5) -> str:
    """Запасной путь: поиск по меткам Wikidata + P345 в одном запросе."""
    url = (
        f"{WD_API}?action=wbsearchentities&format=json&language=ru&uselang=ru"
        f"&search={urllib.parse.quote(title)}&limit={limit}"
    )
    try:
        hits = _get(url).get("search") or []
    except Exception:
        return ""
    qids = [h["id"] for h in hits if h.get("id")]
    if not qids:
        return ""
    url = (
        f"{WD_API}?action=wbgetentities&format=json&props=claims"
        f"&ids={'|'.join(qids)}"
    )
    try:
        data = _get(url)
    except Exception:
        return ""
    entities = data.get("entities") or {}
    for qid in qids:  # порядок выдачи поиска = порядок релевантности
        for claim in ((entities.get(qid) or {}).get("claims", {}).get("P345") or []):
            value = (claim.get("mainsnak", {}).get("datavalue") or {}).get("value")
            if isinstance(value, str) and value.startswith("tt"):
                return value
    return ""


def resolve_imdb(title: str) -> str:
    """Русское название тайтла → IMDb id ('tt…') или ''.

    Сначала Википедия с контекстом («<название> сериал», затем «фильм»),
    затем поиск по меткам Wikidata. Оба пути без ключа.
    """
    query = (title or "").strip()
    if not query:
        return ""
    wanted = _norm(query)

    for hint in HINTS:
        for page in _wiki_search(f"{query} {hint}")[:2]:
            # Статья должна быть про этот тайтл: «Кухня (телесериал)», «Интерны».
            if _norm(page) != wanted:
                continue
            imdb = _imdb_of(_page_qid(page))
            if imdb:
                return imdb

    return _search_labels(query)
