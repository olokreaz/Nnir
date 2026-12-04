"""NNIR — «мозг» (backend).

Здесь нет ни базы, ни файлов: пользователи, каталог, заказы, постеры и
скачанные фильмы живут в data-сервисе (Postgres + ffmpeg). Этот процесс
занимается внешними источниками и решениями: TMDB/Кинопоиск/OMDB/Shikimori,
торрент-трекеры, ночное наполнение каталога, модерация тяжёлых заказов.

Благодаря этому api stateless и ставится на любой сервер: он знает только
NNIR_DATA_URL и общий секрет NNIR_DATA_TOKEN.

Запуск: uvicorn app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import snowballstemmer
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

import core_catalog as CAT
import core_db
import data_client as DATA
import passwd_compat as PASSWD
from trackers import search_all_trackers
from omdb import OMDB_API, TITLE_MAP
import shikimori as SHIKI
import wikidata as WIKI
import kinopoisk as KP
import tmdb as TMDB
import discover as DISC

logging.basicConfig(level=os.environ.get("NNIR_LOG_LEVEL", "INFO").upper())
log = logging.getLogger("nnir.brain")

BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    """Подхватить KEY=VALUE из файла секретов при локальном запуске.

    В docker переменные приходят через env_file в compose (`it/.env` — симлинк
    на `../secrets.env`); без этого локальный `uvicorn app:app` молча работал бы
    без обогащения. Сам файл секретов лежит вне репозитория и в образ не
    копируется.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# it/backend -> it -> student/secrets.env. В контейнере переменные уже в env.
_load_env_file(BASE_DIR.parent.parent / "secrets.env")

OMDB_KEY = os.environ.get("NNIR_OMDB_KEY", "").strip()
OMDB_TIMEOUT_S = 12
OMDB_SEARCH_PAGE = 1
OMDB_REFRESH_HOURS = 6

REDIS_URL = os.environ.get("REDIS_URL", "").strip()
SEARCH_CACHE_TTL_S = 25 * 60
SHIKI_CACHE_TTL_S = 6 * 3600
TORRENT_CACHE_TTL_S = 20 * 60
TORRENT_PEEK_TTL_S = 24 * 3600
SIMILAR_CACHE_TTL_S = 6 * 3600
# Каталог лежит в data, а «мозг» дёргает его на КАЖДЫЙ запрос /api/titles,
# /api/genres и поиска (≈430 КБ JSON). Кешируем на 20 с, а при недоступной
# data отдаём последнюю удачную копию: рестарт data больше не превращается в
# 500 на каталоге.
TITLES_CACHE_TTL_S = 20
_titles_cache: tuple[float, list[dict]] | None = None
_titles_lock = threading.Lock()


def titles_cached() -> list[dict]:
    """Каталог из кеша, который обновляет фоновая задача.

    Читать базу прямо здесь нельзя: большинство обработчиков синхронные и
    выполняются в threadpool, где нет своего event loop. Поэтому каталог
    обновляет async-задача, а здесь — только чтение готового снимка.
    """
    with _titles_lock:
        if _titles_cache:
            return _titles_cache[1]
    return []


async def _titles_refresher() -> None:
    """Держит снимок каталога свежим: своя база, 20 секунд, без похода в data."""
    global _titles_cache
    while True:
        try:
            rows = await core_db.titles()
            with _titles_lock:
                _titles_cache = (time.time(), rows)
        except Exception as exc:  # noqa: BLE001 — база может быть недоступна
            log.warning("каталог: обновление снимка не удалось (%s)", exc)
        await asyncio.sleep(TITLES_CACHE_TTL_S)

DISCOVER_MAX_NEW = int(os.environ.get("NNIR_DISCOVER_MAX", "60") or 60)
DISCOVER_MIN_YEAR = int(os.environ.get("NNIR_DISCOVER_MIN_YEAR", "1950") or 1950)
DISCOVER_HOUR = int(os.environ.get("NNIR_DISCOVER_HOUR", "3") or 3)
DISCOVER_ENABLED = os.environ.get("NNIR_DISCOVER", "1").strip().lower() not in {"0", "off", "false", "no"}
DISCOVER_START_DELAY = int(os.environ.get("NNIR_DISCOVER_START_DELAY", "0") or 0)

# Срезы статистики: раз в N минут пишем счётчики в nnir_core.stats_snapshots,
# из истории рисуются дашборды админки и собирается выгрузка для модели.
STATS_ENABLED = os.environ.get("NNIR_STATS", "1").strip().lower() not in {"0", "off", "false", "no"}
STATS_INTERVAL_MIN = max(1, int(os.environ.get("NNIR_STATS_INTERVAL_MIN", "15") or 15))
STATS_RETENTION_DAYS = max(1, int(os.environ.get("NNIR_STATS_RETENTION_DAYS", "90") or 90))

HEAVY_SIZE_BYTES = 50 * 1024**3  # 50 ГБ — такие заказы ждут одобрения админа

SESSION_COOKIE = "nnir_token"
_main_loop: asyncio.AbstractEventLoop | None = None
_omdb_refresh_lock = asyncio.Lock()
_omdb_refresh_task: asyncio.Task | None = None
_discover_lock = asyncio.Lock()
_similar_tasks: dict[str, asyncio.Task] = {}

app = FastAPI(title="NNIR backend (brain)")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------- Кеш ------------------------------------ #

_redis = None


def get_redis():
    """Ленивый клиент Redis. None — Redis недоступен, работаем без кеша."""
    global _redis
    if not REDIS_URL:
        return None
    if _redis is None:
        try:
            import redis.asyncio as aredis

            _redis = aredis.from_url(REDIS_URL, socket_connect_timeout=1.5, socket_timeout=1.5)
        except Exception:
            _redis = None
    return _redis


def _cache_key(query: str) -> str:
    return f"nnir:search:{query.strip().lower()}"


async def _redis_get(key: str) -> list[dict] | None:
    r = get_redis()
    if r is None:
        return None
    try:
        raw = await r.get(key)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, list) else None
    except Exception:
        return None


async def _redis_set(key: str, titles: list[dict], ttl: int = SEARCH_CACHE_TTL_S) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.set(key, json.dumps(titles, ensure_ascii=False), ex=ttl)
    except Exception:
        pass


# --------------------------- Авторизация (через data) ---------------------- #


def _token_of(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.cookies.get(SESSION_COOKIE) or "").strip()


def _user_dto(row: dict) -> dict:
    """Сессия из nnir_core → форма, в которой её ждёт остальной код."""
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "avatarColor": row.get("avatar_color") or "",
        "isAdmin": bool(row.get("is_admin")),
        "banned": bool(row.get("banned")),
    }


async def current_user(request: Request) -> dict:
    token = _token_of(request)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "Требуется авторизация (Bearer-токен или cookie сессии).")
    # Сессии — домен мозга: спрашиваем свою базу, а не data (её /api/auth/me
    # снят вместе с остальным пользовательским доменом).
    row = await core_db.user_by_token(token)
    if not row:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный или истёкший токен.")
    if row.get("banned"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Аккаунт заблокирован администратором.")
    return _user_dto(row)


async def admin_user(request: Request) -> dict:
    """Админский домен не подтверждает, что он существует.

    Аноним, обычный пользователь и забаненный получают 404 — как будто такого
    пути нет. Прежние 401/403 выдавали наличие админки и приглашали перебирать
    её эндпоинты; «просим войти» остаётся только у обычных закрытых разделов.
    """
    if not core_db.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "База мозга не подключена")
    user = await core_db.user_by_token(_token(request))
    if not user or user.get("banned") or not user.get("is_admin"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Не найдено")
    return _user_dto(user)


# ------------------------- Поиск (чистые функции) -------------------------- #
# Морфология, транслитерация, синонимы, опечатки, все текстовые поля каталога.

#  - AND-логика по токенам запроса + релевантность (название > теги > описание).

_RU_STEMMER = snowballstemmer.stemmer("russian")
_EN_STEMMER = snowballstemmer.stemmer("english")



_TRANSLIT_RU_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

# Обратная латинская → русская (упрощённо, для частых окончаний).
_TRANSLIT_LAT_RU = {
    "zh": "ж", "ts": "ц", "ch": "ч", "sh": "ш", "sch": "щ", "yu": "ю", "ya": "я",
    "kh": "х", "a": "а", "b": "б", "v": "в", "g": "г", "d": "д", "e": "е",
    "z": "з", "i": "и", "y": "ы", "k": "к", "l": "л", "m": "м", "n": "н",
    "o": "о", "p": "п", "r": "р", "s": "с", "t": "т", "u": "у", "f": "ф",
    "h": "х", "c": "ц",
}


def translit_ru_to_lat(text: str) -> str:
    """«интерны» → «interny»."""
    out = []
    for ch in text.lower():
        if ch in _TRANSLIT_RU_LAT:
            out.append(_TRANSLIT_RU_LAT[ch])
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return "".join(out)


def translit_lat_to_ru(text: str) -> str:
    """«interny» → «интерны» (жадные двусложные соответствия)."""
    out, i = [], 0
    lower = text.lower()
    while i < len(lower):
        for digraph in ("zh", "ts", "ch", "sh", "sch", "yu", "ya", "kh"):
            if lower.startswith(digraph, i):
                out.append(_TRANSLIT_LAT_RU[digraph])
                i += len(digraph)
                break
        else:
            out.append(_TRANSLIT_LAT_RU.get(lower[i], lower[i]))
            i += 1
    return "".join(out)


# Синонимы: каноническое слово → набор эквивалентов (все стемлятся при индексации).
_SYNONYMS: dict[str, list[str]] = {
    "комедия": ["смешн", "смешно", "юмор", "прикол", "комедийный", "весёлый", "смешной"],
    "боевик": ["экшен", "action", "боевой", "перестрелк"],
    "ужасы": ["хоррор", "horror", "страшн", "мистика", "жутк"],
    "фантастика": ["sci-fi", "scifi", "научная фантастика", "космос", "футур"],
    "драма": ["серьёзн", "мелодрама", "переживан"],
    "триллер": ["напряжённ", "саспенс", "suspense", "детективн"],
    "аниме": ["японская анимация", "анимация", "мультфильм"],
    "детектив": ["расследован", "загадк", "сыщик"],
    "фэнтези": ["fantasy", "магическ", "волшебн"],
    "исторический": ["историчн", "эпох"],
    "любовь": ["романтика", "романтическ", "влюблён"],
}

_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+")

# Стоп-слова: не участвуют в поиске (шумовые токены в описаниях и тегах).
_STOPWORDS = {
    "и", "в", "во", "на", "по", "с", "со", "к", "ко", "у", "о", "об", "от",
    "из", "за", "для", "до", "про", "не", "ни", "что", "как", "так", "же",
    "а", "но", "или", "это", "тот", "то", "все", "всё", "его", "её", "их",
    "он", "она", "оно", "они", "мы", "вы", "ты", "я", "бы", "ли", "вот",
    "где", "когда", "потому", "чтобы", "между", "над", "под", "перед", "при",
    "a", "an", "the", "of", "in", "on", "to", "for", "with", "and", "or",
    "at", "by", "from", "as", "is", "it", "its",
}

# Минимальная длина корня для «префиксного» совпадения (иначе «и» зацепит всё).
_PREFIX_MIN_LEN = 4


def stem_token(token: str) -> str:
    """Корень токена: русский или английский стеммер + транслит-варианты."""
    if any("\u0400" <= ch <= "\u04ff" for ch in token):
        return _RU_STEMMER.stemWord(token)
    return _EN_STEMMER.stemWord(token)


def expand_token(token: str) -> set[str]:
    """Все варианты слова для сопоставления: стем, транслиты, синонимы."""
    token = token.lower()
    variants = {stem_token(token)}
    variants.add(token)
    ru_lat = translit_ru_to_lat(token).strip()
    if ru_lat and ru_lat != token:
        variants.add(stem_token(ru_lat))
        variants.add(ru_lat)
    lat_ru = translit_lat_to_ru(token).strip()
    if lat_ru and lat_ru != token:
        variants.add(stem_token(lat_ru))
        variants.add(lat_ru)
    # Синонимы: если токен сам является синонимом — добавляем канон; если канон — синонимы.
    for canon, syns in _SYNONYMS.items():
        if token in syns or token == canon:
            variants.add(stem_token(canon))
            for s in syns:
                variants.add(stem_token(s))
    return variants


def tokenize(text: str) -> list[str]:
    """Слова из текста (нижний регистр, без стоп-слов)."""
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


# Категории: код → русская метка (для поиска «сериал», «аниме», «классика»).
_CATEGORY_LABELS = {
    "classic": "классика старые фильмы советское кино",
    "rus": "российские сериалы русские",
    "anime": "аниме японская анимация",
    "series": "зарубежные сериалы иностранные сериалы",
}


def build_title_text(t: dict) -> str:
    """Все текстовые поля тайтла одним текстом для индексации."""
    parts = [
        t.get("title", ""),
        t.get("genre", ""),
        t.get("description", ""),
        _CATEGORY_LABELS.get(t.get("category", ""), t.get("category", "")),
    ]
    parts.extend(t.get("cast") or [])
    parts.extend(t.get("tags") or [])
    for a in t.get("awards") or []:
        parts.append(f"{a.get('award', '')} {a.get('category', '')}")
    if t.get("aiSummary"):
        parts.append(t["aiSummary"])
    return " ".join(parts)


def title_index(t: dict) -> dict[str, set[str]]:
    """Токены тайтла по полям: field -> набор вариантов (стем+транслит+синонимы)."""
    fields: dict[str, set[str]] = {}
    title_text = t.get("title", "")
    genre = t.get("genre", "")
    tags = t.get("tags") or []
    rest = build_title_text(t)
    # Убираем из «всего» поля, продублированные в сильных — вес неважен, важна карта.
    fields["title"] = set(tokenize(title_text))
    fields["genre"] = set(tokenize(genre))
    fields["tags"] = set(tokenize(" ".join(tags)))
    fields["all"] = set(tokenize(rest))
    return fields


def _stem_match(query_variant: str, field_tokens: set[str]) -> bool:
    """Совпадает ли вариант запроса с корнем поля.
    Точное равенство — всегда; префиксное сравнение — только для достаточно
    длинных корней (иначе «и» зацепит «инженер», «интерны», «история»…)."""
    if query_variant in field_tokens:
        return True
    if len(query_variant) < _PREFIX_MIN_LEN:
        return False
    return any(
        len(s) >= _PREFIX_MIN_LEN and (s.startswith(query_variant) or query_variant.startswith(s))
        for s in field_tokens
    )


# Порог похожести для «названия с опечатками» (difflib ratio).
_FUZZY_RATIO = 0.72
# Стём-сравнение даёт короткие корни — случайные анаграммы близки, порог выше.
_FUZZY_STEM_RATIO = 0.80
# Для коротких токенов (1-2 буквы) fuzzy не применяем — слишком шумно.
_FUZZY_MIN_LEN = 4


def _fuzzy_match(query_token: str, field_tokens: set[str]) -> bool:
    """Частичное совпадение по похожести: «тажки» ~ «тяжкие», «интэрны» ~ «интерны».
    Сравнивает токен запроса с каждым токеном поля через difflib.SequenceMatcher,
    в т.ч. со стем-вариантами (но с более высоким порогом — иначе анаграммы
    вроде «тажк»~«атак» дают ложные срабатывания)."""
    if len(query_token) < _FUZZY_MIN_LEN:
        return False
    query_stem = stem_token(query_token)
    for s in field_tokens:
        if len(s) < _FUZZY_MIN_LEN:
            continue
        if not (set(query_token[:2]) & set(s[:2])):
            continue
        if difflib.SequenceMatcher(None, query_token, s).ratio() >= _FUZZY_RATIO:
            return True
        # Стеминг сокращает «тяжки»→«тяжк» и «тяжкие»→«тяжк» — похожесть растёт.
        if difflib.SequenceMatcher(None, query_stem, stem_token(s)).ratio() >= _FUZZY_STEM_RATIO:
            return True
    return False


# Частые опечатки: клавиатурный промах даёт лишнюю букву, удвоенную согласную
# («безработнный» → «безработный», «тетраддь» → «тетрадь») или «ъ/ь» вместо гласной.
_TYPO_SUBS = {
    "бб": "б", "вв": "в", "гг": "г", "дд": "д", "жж": "ж", "зз": "з",
    "кк": "к", "лл": "л", "мм": "м", "нн": "н", "пп": "п", "рр": "р",
    "сс": "с", "тт": "т", "фф": "ф", "хх": "х", "цц": "ц", "чч": "ч",
    "шш": "ш", "щщ": "щ", "ъь": "",
    "аа": "а", "ее": "е", "ии": "и", "оо": "о", "уу": "у", "ыы": "ы", "ээ": "э",
}


def _correct_typos(query: str) -> list[str]:
    """Возможные исправления запроса с опечатками (по убыванию правдоподобия).
    Сжимает повторяющиеся буквы: «безработнный»→«безработный», «тетраддь»→«тетрадь».
    Возвращает список кандидатов без исходного запроса (исходник — у самого вызывающего).
    """
    q = query.strip().lower()
    if len(q) < 3:
        return []
    # Кандидат 1 — самый вероятный: сжать любую повторяющуюся пару.
    fixed = q
    for pair, repl in _TYPO_SUBS.items():
        fixed = fixed.replace(pair, repl)
    cands = []
    if fixed != q:
        cands.append(fixed)
    # Кандидат 2 — убрать одну любую повторяющуюся букву (если пар было несколько).
    dedup = re.sub(r"(.)\1+", r"\1", q)
    if dedup != q and dedup != fixed:
        cands.append(dedup)
    return cands


def search_titles(rows: list[dict], query: str) -> list[dict]:
    """Ищет тайтлы по запросу, возвращает с сортировкой по релевантности."""
    q = query.strip().lower()
    if not q:
        return rows
    q_tokens = tokenize(q)
    if not q_tokens:
        return []

    # Предрасчёт вариантов каждого токена запроса.
    q_variants = [expand_token(t) for t in q_tokens]

    scored: list[tuple[int, dict]] = []
    for t in rows:
        idx = title_index(t)
        # Поля считаются сильными (название/теги/жанр) или слабыми (всё остальное).
        strong = idx["title"] | idx["tags"] | idx["genre"]
        weak = idx["all"]
        hit = 0
        strong_hits = 0
        for i, variants in enumerate(q_variants):
            q_token = q_tokens[i]
            if any(_stem_match(v, strong) for v in variants):
                hit += 1
                strong_hits += 1
                continue
            # Опечатки: похожее слово в названии/тегах/жанре.
            if _fuzzy_match(q_token, strong):
                hit += 1
                strong_hits += 1
                continue
            if any(_stem_match(v, weak) for v in variants) or _fuzzy_match(q_token, weak):
                hit += 1
        if hit == len(q_variants):
            # Релевантность: сильные поля важнее, длинные совпадения важнее.
            score = strong_hits * 3 + (hit - strong_hits)
            score += len(q)  # более специфичный запрос — выше
            scored.append((score, t))

    scored.sort(key=lambda p: (-p[0], -p[1].get("rating", 0)))
    return [t for _, t in scored]



# ------------------------ OMDB-поиск (словарь + транслит) ------------------ #

def _omdb_search_sync(query: str) -> list[dict]:
    """Поиск по OMDB (s=query). Возвращает список сырых результатов."""
    if not OMDB_KEY:
        return []
    url = OMDB_API + "?" + urllib.parse.urlencode({
        "s": query, "apikey": OMDB_KEY, "page": OMDB_SEARCH_PAGE,
    })
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("Response") == "True":
            return data.get("Search", [])
        return []
    except Exception:
        return []


# Русские прокатные названия → английские (для внешнего поиска по OMDB,
# который кириллицу не понимает). Ключ — как вводит пользователь.
_RU_TO_EN_SEARCH = {
    "во все тяжкие": "Breaking Bad",
    "тетрадь смерти": "Death Note",
    "атака титанов": "Attack on Titan",
    "врата штейна": "Steins;Gate",
    "стальной алхимик": "Fullmetal Alchemist",
    "игра престолов": "Game of Thrones",
    "шерлок": "Sherlock",
    "миллиарды": "Billions",
    "офис": "The Office",
    "клинок, рассекающий демонов": "Demon Slayer",
    "интерстеллар": "Interstellar",
    "начало": "Inception",
    "матрица": "The Matrix",
    "бриллиантовая рука": "The Diamond Arm",
    "джентльмены удачи": "Gentlemen of Fortune",
    "служебный роман": "Office Romance",
    "операция ы": "Operation Y",
    "иван васильевич": "Ivan Vasilievich Changes Profession",
}


async def omdb_search(query: str) -> list[dict]:
    """Поиск по OMDB без блокировки event loop. Кириллический запрос сначала
    ищется по словарю русских названий, затем — транслитом (OMDB понимает только
    латиницу), и только потом — как есть."""
    candidates = [query]
    has_cyrillic = any("\u0400" <= ch <= "\u04ff" for ch in query)
    if has_cyrillic:
        # 1) точное русское название из словаря
        exact = _RU_TO_EN_SEARCH.get(query.strip().lower())
        if exact:
            candidates.insert(0, exact)
        # 2) транслитерация
        translit = translit_ru_to_lat(query)
        if translit.strip() and translit != query:
            candidates.append(translit.strip())

    seen: set[str] = set()
    results: list[dict] = []
    for cand in candidates:
        if not cand:
            continue
        batch = await asyncio.to_thread(_omdb_search_sync, cand)
        for r in batch:
            imdb = r.get("imdbID", "")
            if imdb and imdb not in seen:
                seen.add(imdb)
                results.append(r)
        if results and cand != query:
            break  # нашли по словарю/транслиту — не дублируем живой запрос
    return results



# ------------------------- Обогащение: поля поверх ------------------------- #

def _apply_omdb_to_title(t: dict, omdb: dict, poster_local: str) -> dict:
    """Обогащает тайтл данными OMDB, не трогая поля, которых в OMDB нет."""
    t["poster"] = poster_local if poster_local else t["poster"]
    if omdb.get("Plot") and omdb["Plot"] != "N/A":
        t["description"] = omdb["Plot"]
    if omdb.get("imdbRating") and omdb["imdbRating"] != "N/A":
        try:
            t["rating"] = round(float(omdb["imdbRating"]), 1)
        except ValueError:
            pass
    if omdb.get("Actors") and omdb["Actors"] != "N/A":
        t["cast"] = [a.strip() for a in omdb["Actors"].split(",")][:6]
    if omdb.get("Runtime") and omdb["Runtime"] != "N/A" and omdb.get("Type") == "movie":
        m = re.match(r"(\d+)", omdb["Runtime"])
        if m:
            t["duration"] = int(m.group(1))
    return t


def _looks_like_anime(omdb: dict) -> bool:
    """Классификация по OMDB: аниме = жанр Animation/Anime и страна Japan.

    Нужна для тайтлов, которые в каталоге помечены не как anime, но по факту
    аниме: их тоже индексируем из Shikimori (аниме-базы), а не только из OMDB.
    """
    genres = (omdb.get("Genre") or "").lower()
    country = (omdb.get("Country") or "").lower()
    return ("animation" in genres or "anime" in genres) and "japan" in country


def _apply_kp_to_title(t: dict, kp: dict) -> dict:
    """Поля Кинопоиска поверх каталоговых: русское описание, жанр, оценка КП, постер."""
    if kp.get("description"):
        t["description"] = kp["description"]
    if kp.get("genre"):
        t["genre"] = kp["genre"]
    if kp.get("tags"):
        t["tags"] = kp["tags"]
    if kp.get("rating"):
        t["rating"] = kp["rating"]
    if kp.get("poster"):
        t["poster"] = kp["poster"]
    return t


def _apply_tmdb_to_title(t: dict, data: dict) -> dict:
    """Поля TMDB поверх каталоговых: описание на русском, жанр, оценка, актёры."""
    if data.get("description"):
        t["description"] = data["description"]
    if data.get("genre"):
        t["genre"] = data["genre"]
    if data.get("tags"):
        t["tags"] = data["tags"]
    if data.get("rating"):
        t["rating"] = data["rating"]
    if data.get("cast"):
        t["cast"] = data["cast"]
    if data.get("poster"):
        t["poster"] = data["poster"]
    if data.get("duration") and not t.get("duration"):
        t["duration"] = data["duration"]
    if data.get("year") and not t.get("year"):
        t["year"] = data["year"]
    return t



def abs_asset(url: str | None) -> str:
    """Путь картинки → абсолютный от корня.

    В каталоге часть постеров записана без ведущего слэша ('img/kuhnya.jpg').
    На главной браузер такой путь ещё разрешает от корня, а на вложенном
    маршруте (/title/kuhnya, /genre/…) — относительно него, получается
    /title/img/kuhnya.jpg и битая картинка. Поэтому наружу всегда отдаём '/img/…'.
    """
    p = (url or "").strip()
    if p and not p.startswith(("/", "http://", "https://", "data:")):
        return "/" + p
    return p



_GENRE_SPLIT = re.compile(r"[,;/|]+")


def split_genres(raw: Any) -> list[str]:
    """'драма, триллер' → ['драма', 'триллер'] (без пустых и дублей)."""
    out: list[str] = []
    seen: set[str] = set()
    for part in _GENRE_SPLIT.split(str(raw or "")):
        g = part.strip()
        key = g.lower()
        if g and key not in seen:
            seen.add(key)
            out.append(g)
    return out



# ----------------------- Внешние тайтлы в модель Title --------------------- #

def external_to_title(omdb: dict, poster_local: str) -> dict:
    """Сырой результат OMDB (поиск или полные данные) → модель Title фронта.
    Если есть полные данные (plot=full) — рейтинг и описание попадают в карточку."""
    # год из "2008–2013" -> 2008
    year = 0
    m = re.match(r"(\d{4})", (omdb.get("Year") or ""))
    if m:
        year = int(m.group(1))
    rating = 0.0
    try:
        rating = round(float(omdb.get("imdbRating", 0) or 0), 1)
    except (ValueError, TypeError):
        pass
    plot = omdb.get("Plot", "")
    if plot in ("N/A", "N/A"):
        plot = ""
    return {
        "id": omdb.get("imdbID", ""),
        "title": omdb.get("Title", "Без названия"),
        "year": year,
        "genre": omdb.get("Genre", omdb.get("Type", "movie")).split(",")[0].strip(),
        "rating": rating,
        "category": "series" if omdb.get("Type") == "series" else "classic",
        "description": plot,
        "poster": poster_local or omdb.get("Poster", ""),
        "likes": 0,
        "addedAt": now_iso(),
        "cast": [a.strip() for a in (omdb.get("Actors", "") or "").split(",") if a.strip()][:6],
        "tags": [],
        "awards": [],
        "stills": [],
        "external": True,                   # пометка: тайтл из внешнего поиска
        "externalQuery": "",
    }



def _download_poster(url: str, owner: str, key: str = "cover") -> str:
    """Картинку качает data-сервис: у «мозга» нет диска и не должно быть."""
    if not url:
        return ""
    return DATA.fetch_asset(url, "poster", owner, key)


# ------------------------- Поиск по внешним базам -------------------------- #


def _omdb_by_id_sync(imdb_id: str) -> dict | None:
    if not OMDB_KEY or not imdb_id:
        return None
    url = OMDB_API + "?" + urllib.parse.urlencode({"i": imdb_id, "plot": "full", "apikey": OMDB_KEY})
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("Response") == "True" else None
    except Exception:
        return None


async def omdb_title_by_id(imdb_id: str) -> dict | None:
    return await asyncio.to_thread(_omdb_by_id_sync, imdb_id)


async def search_omdb_with_cache(query: str) -> list[dict]:
    """Поиск по OMDB: Redis → живой запрос. Найденное кладём в data."""
    norm_q = query.strip().lower()
    cached = await _redis_get(_cache_key(norm_q))
    if cached is not None:
        return cached

    raw = await omdb_search(norm_q)
    titles: list[dict] = []
    for r in raw:
        imdb = r.get("imdbID", "")
        if not imdb:
            continue
        full = await omdb_title_by_id(imdb)
        poster = ""
        if full and full.get("Poster") and full["Poster"] != "N/A":
            poster = await asyncio.to_thread(_download_poster, full["Poster"], f"ext:{imdb}")
        titles.append(external_to_title(full or r, poster))
        try:
            await asyncio.to_thread(DATA.put_external_title, imdb, full or r, poster, norm_q[:80])
        except DATA.DataError as e:
            log.warning("external title не сохранён: %s", e.message)
    await _redis_set(_cache_key(norm_q), titles)
    return titles


async def search_shikimori_with_cache(query: str) -> list[dict]:
    """Поиск аниме: Redis → Shikimori. Найденное кладём в data (id `shi<id>`)."""
    norm_q = query.strip().lower()
    key = f"nnir:search:shiki:{norm_q}"
    cached = await _redis_get(key)
    if cached is not None:
        return cached

    raw = await asyncio.to_thread(SHIKI.search_sync, query)
    titles: list[dict] = []
    if raw:
        gate = asyncio.Semaphore(3)  # Shikimori вежлив к ~5 rps

        async def enrich(anime: dict):
            sid = anime.get("id")
            if not sid:
                return None
            try:
                async with gate:
                    full = await asyncio.to_thread(SHIKI.title_sync, int(sid)) or anime
            except (TypeError, ValueError):
                full = anime
            poster = ""
            poster_url = SHIKI._poster_url(full)
            if poster_url.startswith("http"):
                async with gate:
                    poster = await asyncio.to_thread(_download_poster, poster_url, f"ext:shi{sid}")
            return full, poster

        enriched = await asyncio.gather(*(enrich(a) for a in raw))
        for anime, item in zip(raw, enriched):
            if not item:
                continue
            full, poster = item
            titles.append(SHIKI.to_title(full, poster))
            try:
                await asyncio.to_thread(DATA.put_external_title, f"shi{anime.get('id')}", full, poster, query[:80])
            except DATA.DataError as e:
                log.warning("shi-тайтл не сохранён: %s", e.message)
    await _redis_set(key, titles, SHIKI_CACHE_TTL_S)
    return titles


def get_external_title(imdb_id: str) -> dict | None:
    """Детальная внешнего тайтла из data (постер уже локальный)."""
    ext = CAT.run_sync(lambda: CAT.external_title(imdb_id))
    if not ext:
        return None
    omdb = ext.get("omdb") or {}
    poster = ext.get("posterLocal") or ""
    if imdb_id.startswith("shi"):
        return SHIKI.to_title(omdb, poster)
    return external_to_title(omdb, poster)


# ------------------------------ Обогащение -------------------------------- #

KP_PRIMARY_CATEGORIES = {"rus", "classic"}


async def _tmdb_lookup(row: dict) -> dict | None:
    if not TMDB.available():
        return None
    title = (row.get("title") or "").strip()
    if not title:
        return None
    try:
        year = int(row.get("year") or 0) or None
    except (TypeError, ValueError):
        year = None
    items = await asyncio.to_thread(TMDB.search, title, year)
    found = TMDB.best_match(items, title, year)
    if not found:
        return None
    media_type = found.get("media_type") or ("tv" if found.get("name") else "movie")
    tmdb_id = found.get("id")
    full = (await asyncio.to_thread(TMDB.details, media_type, tmdb_id) if tmdb_id else None) or found
    data = TMDB.to_title(full, media_type)
    poster_path = full.get("poster_path") or found.get("poster_path") or ""
    poster = await asyncio.to_thread(_download_poster, TMDB.poster_url(poster_path), f"title:{row['id']}")
    if poster:
        data["poster"] = poster
    return data


async def _kp_lookup(row: dict) -> dict | None:
    """Тайтл из Кинопоиска по русскому названию + постер (картинку качает data)."""
    if not KP.available():
        return None
    title = (row.get("title") or "").strip()
    if not title:
        return None

    films = await asyncio.to_thread(KP.search_sync, title)
    film = KP.best_match(films, title)
    if not film:
        return None

    poster = await asyncio.to_thread(
        _download_poster,
        film.get("posterUrl") or film.get("posterUrlPreview") or "",
        f"title:{row['id']}",
    )
    data = KP.to_title(film, poster)

    # В поисковой выдаче описание бывает обрезано/пустым — добираем полную карточку.
    if not data.get("description") or not data.get("genre"):
        full = await asyncio.to_thread(KP.film_sync, film.get("filmId"))
        if full:
            more = KP.to_title(full, poster)
            for field in ("description", "genre", "tags", "rating"):
                if not data.get(field) and more.get(field):
                    data[field] = more[field]
    return data


async def _shiki_enrich(row: dict, base: dict | None = None, force: bool = False) -> dict | None:
    if (row.get("category") or "") != "anime" and not force:
        return None
    shiki = await asyncio.to_thread(SHIKI.search_sync, (row.get("title") or "").strip()[:60])
    if not shiki or not shiki[0].get("id"):
        return None
    candidate = next(
        (a for a in shiki if "missing_" not in ((a.get("image") or {}).get("original") or "")), shiki[0],
    )
    full = await asyncio.to_thread(SHIKI.title_sync, int(candidate["id"])) or candidate
    poster = await asyncio.to_thread(_download_poster, SHIKI._poster_url(full), f"title:{row['id']}")
    st = SHIKI.to_title(full, poster)
    t = dict(base or {})
    t["description"] = st["description"] or t.get("description", "")
    t["genre"] = st["genre"] or t.get("genre", "")
    t["tags"] = st["tags"] or t.get("tags", [])
    if st["poster"]:
        t["poster"] = st["poster"]
    if st["rating"]:
        t["rating"] = st["rating"]
    return t


def _omdb_by_params_sync(params: dict) -> dict | None:
    """Полные данные OMDB по названию из TITLE_MAP (как в прежней версии)."""
    if not OMDB_KEY or not params:
        return None
    query = {"apikey": OMDB_KEY, "plot": "full"}
    query.update({k: v for k, v in params.items() if v})
    url = OMDB_API + "?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(url, timeout=OMDB_TIMEOUT_S) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if data.get("Response") == "True" else None
    except Exception:
        return None


async def refresh_single(title_id: str) -> bool:
    """Обогатить один тайтл: TMDB → Кинопоиск → OMDB (+Wikidata) → Shikimori.
    Результат уходит в data одним upsert-ом (меняются только присланные поля)."""
    row = await CAT.title_row(title_id)
    if not row:
        return False
    category = row.get("category") or ""
    tmdb = await _tmdb_lookup(row)
    kp = None
    if tmdb is None and category in KP_PRIMARY_CATEGORIES:
        kp = await _kp_lookup(row)

    omdb = None
    imdb_id = row.get("lookupImdbId") or ""
    if tmdb is None and kp is None:
        params = TITLE_MAP.get(title_id)
        omdb = await asyncio.to_thread(_omdb_by_params_sync, params) if (params and OMDB_KEY) else None
        if omdb is None and OMDB_KEY:
            if not imdb_id:
                imdb_id = await asyncio.to_thread(WIKI.resolve_imdb, (row.get("title") or "").strip())
                await asyncio.sleep(0.2)
            if imdb_id:
                omdb = await omdb_title_by_id(imdb_id)
        if omdb is None:
            kp = await _kp_lookup(row)

    patch: dict[str, Any] = {"id": title_id}
    if tmdb is not None:
        t = _apply_tmdb_to_title(dict(row), tmdb)
        source_omdb: dict[str, Any] = {"source": "tmdb", "tmdbId": tmdb.get("tmdbId"),
                                       "mediaType": tmdb.get("mediaType")}
    elif kp is not None:
        t = _apply_kp_to_title(dict(row), kp)
        source_omdb = {"source": "kinopoisk", "filmId": kp.get("filmId")}
    elif omdb is not None:
        poster = await asyncio.to_thread(_download_poster, omdb.get("Poster", ""), f"title:{title_id}")
        t = _apply_omdb_to_title(dict(row), omdb, poster or "")
        source_omdb = omdb
    else:
        t = dict(row)
        source_omdb = {}

    anime_hint = (tmdb is not None and TMDB.looks_like_anime(tmdb)) or (
        omdb is not None and _looks_like_anime(omdb)
    )
    shiki = await _shiki_enrich(row, t, force=anime_hint)
    if shiki:
        t = shiki

    enriched = tmdb is not None or omdb is not None or shiki is not None or kp is not None
    patch["omdb"] = json.dumps(source_omdb or {}, ensure_ascii=False)
    if imdb_id:
        patch["lookupImdbId"] = imdb_id
        patch["lookupSource"] = "wikidata"
    if enriched:
        patch.update({
            "description": t.get("description") or row.get("description") or "",
            "rating": float(t.get("rating") or 0),
            "genre": t.get("genre") or row.get("genre") or "",
            "cast": t.get("cast") or [],
            "tags": t.get("tags") or [],
            "poster": abs_asset(t.get("poster") or ""),
            "aiSummary": t.get("aiSummary"),
        })
    try:
        await CAT.upsert_titles([patch])
    except Exception as e:  # noqa: BLE001 — база или данные могут подвести
        log.warning("не удалось обогатить %s: %s", title_id, e.message)
        return False
    return enriched


def _needs_refresh(titles: list[dict]) -> bool:
    cutoff = datetime.now(timezone.utc).timestamp() - OMDB_REFRESH_HOURS * 3600
    for t in titles:
        fetched = t.get("omdbFetchedAt")
        if not fetched:
            return True
        try:
            if datetime.fromisoformat(str(fetched).replace("Z", "+00:00")).timestamp() < cutoff:
                return True
        except (ValueError, TypeError):
            return True
    return False


async def refresh_all() -> dict:
    async with _omdb_refresh_lock:
        titles = await CAT.titles()
        cutoff = datetime.now(timezone.utc).timestamp() - OMDB_REFRESH_HOURS * 3600
        done = skipped = 0
        for t in titles:
            fetched = t.get("omdbFetchedAt")
            fresh = False
            if fetched:
                try:
                    fresh = datetime.fromisoformat(str(fetched).replace("Z", "+00:00")).timestamp() >= cutoff
                except (ValueError, TypeError):
                    fresh = False
            if fresh:
                skipped += 1
                continue
            try:
                done += 1 if await refresh_single(t["id"]) else 0
            except Exception as exc:  # один тайтл не должен рушить обход
                log.warning("refresh %s: %s", t.get("id"), exc)
            await asyncio.sleep(0.3)
        return {"updated": done, "skipped": skipped}


async def _refresh_all_guarded() -> dict:
    global _omdb_refresh_task
    current = asyncio.current_task()
    if _omdb_refresh_task is not None and _omdb_refresh_task is not current and not _omdb_refresh_task.done():
        return {"updated": 0, "skipped": 0, "note": "обход уже идёт — пропущен"}
    if _omdb_refresh_task is None or _omdb_refresh_task.done():
        _omdb_refresh_task = current
    try:
        return await refresh_all()
    finally:
        if _omdb_refresh_task is current:
            _omdb_refresh_task = None


LAZY_REFRESH_MIN_INTERVAL_S = 15 * 60
_last_refresh_at = 0.0


def trigger_lazy_refresh() -> None:
    """Ленивый запуск обогащения из GET /api/titles (ответ не блокируется).

    Не чаще раза в 15 минут: раньше задача запускалась на КАЖДЫЙ запрос
    каталога, как только предыдущая успевала закончиться, и каждый такой
    прогон тянул из data весь каталог и дёргал OMDB/TMDB.
    """
    global _last_refresh_at
    if not (OMDB_KEY or TMDB.available()):
        return
    if _omdb_refresh_task is not None and not _omdb_refresh_task.done():
        return
    now = time.time()
    if now - _last_refresh_at < LAZY_REFRESH_MIN_INTERVAL_S:
        return
    _last_refresh_at = now
    loop = _main_loop
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_refresh_all_guarded()))
    except RuntimeError:
        pass


async def _periodic_omdb_refresh() -> None:
    while True:
        await asyncio.sleep(OMDB_REFRESH_HOURS * 3600)
        try:
            await _refresh_all_guarded()
        except Exception as exc:
            log.warning("периодическое обогащение: %s", exc)


# ------------------------------- Каталог ---------------------------------- #


@app.get("/api/titles")
def list_titles() -> list[dict]:
    trigger_lazy_refresh()
    return titles_cached()


@app.get("/api/genres")
def list_genres() -> list[dict]:
    counts: dict[str, int] = {}
    spellings: dict[str, str] = {}
    for row in titles_cached():
        for g in split_genres(row.get("genre") or ""):
            key = g.lower()
            spellings.setdefault(key, g)
            counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts, key=lambda k: (-counts[k], k))
    return [{"genre": spellings[k], "count": counts[k]} for k in ordered]


@app.get("/api/genres/{genre}")
def titles_by_genre(
    genre: str,
    sort: str = Query("popular", pattern="^(popular|rating|year|title)$"),
    limit: int = Query(500, ge=1, le=1000),
) -> dict:
    wanted = urllib.parse.unquote(genre).strip().lower()
    items = [
        t for t in titles_cached()
        if wanted in {g.lower() for g in split_genres(t.get("genre") or "")}
    ]
    if sort == "rating":
        items.sort(key=lambda t: t.get("rating") or 0, reverse=True)
    elif sort == "year":
        items.sort(key=lambda t: t.get("year") or 0, reverse=True)
    elif sort == "title":
        items.sort(key=lambda t: (t.get("title") or "").lower())
    else:
        items.sort(key=lambda t: (t.get("likes") or 0, t.get("rating") or 0, t.get("year") or 0), reverse=True)
    return {"genre": genre, "total": len(items), "sort": sort, "items": items[:limit]}


@app.post("/api/omdb/refresh")
async def omdb_refresh(request: Request) -> dict:
    # Ручной запуск обогащения — админская операция: чужому 404, как и всей админке.
    await admin_user(request)
    asyncio.get_running_loop().create_task(_refresh_all_guarded())
    return {"started": True, "note": "обогащение идёт в фоне — статус в omdb каждого тайтла"}


def _external_models() -> list[dict]:
    models: list[dict] = []
    for row in (CAT.run_sync(CAT.external_titles) or []):
        omdb = row.get("omdb") or {}
        poster = row.get("posterLocal") or ""
        if row["imdbId"].startswith("shi"):
            models.append(SHIKI.to_title(omdb, poster))
        else:
            models.append(external_to_title(omdb, poster))
    return models


@app.get("/api/search")
async def search(q: str = "") -> list[dict]:
    """Поиск: каталог + уже найденные внешние тайтлы; промах — в OMDB/Shikimori."""
    local = search_titles(titles_cached() + _external_models(), q)
    q0 = q.strip()
    if q0 and OMDB_KEY and not local:
        searched: list[str] = []
        queries = [q0[:100]] + [c[:100] for c in _correct_typos(q0) if c not in searched]
        seen_ids: set[str] = set()
        for attempt in queries:
            if attempt in searched:
                continue
            searched.append(attempt)
            external = await search_omdb_with_cache(attempt)
            for t in external:
                if t["id"] not in seen_ids:
                    seen_ids.add(t["id"])
                    local.append(t)
            if not external:
                shiki = await search_shikimori_with_cache(attempt)
                for t in shiki:
                    if t["id"] not in seen_ids:
                        seen_ids.add(t["id"])
                        local.append(t)
            if seen_ids:
                break
    return local


@app.get("/api/titles/{title_id}")
def get_title(title_id: str) -> dict:
    row = CAT.run_sync(lambda: CAT.title_row(title_id))
    if row is None:
        ext = get_external_title(title_id)
        if ext is not None:
            return ext
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    trigger_similar_lazy(title_id)
    return row


# ------------------------------ Похожие ----------------------------------- #


async def _prewarm_similar(title_id: str) -> None:
    row = await CAT.title_row(title_id)
    if not row or not row.get("title"):
        return
    q = row["title"][:60]
    ext = await search_omdb_with_cache(q)
    if not ext:
        await search_shikimori_with_cache(q)


def trigger_similar_lazy(title_id: str) -> None:
    loop = _main_loop
    if loop is None or loop.is_closed():
        return
    task = _similar_tasks.get(title_id)
    if task is not None and not task.done():
        return
    try:
        _similar_tasks[title_id] = loop.create_task(_prewarm_similar(title_id))
    except RuntimeError:
        pass


@app.get("/api/titles/{title_id}/similar")
async def similar(title_id: str) -> list[dict]:
    row = await CAT.title_row(title_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    local = [
        t for t in titles_cached()
        if t["id"] != title_id
        and t.get("category") == row.get("category")
        and (set(t.get("tags") or []) & set(row.get("tags") or []) or t.get("genre") == row.get("genre"))
    ][:5]

    external: list[dict] = []
    if OMDB_KEY and row.get("title"):
        cached = await _redis_get(_cache_key(row["title"][:60].strip().lower()))
        if cached:
            external = [t for t in cached if t["id"] != title_id][:6]

    seen = {t["id"] for t in local}
    for t in external:
        if len(local) >= 8:
            break
        if t["id"] not in seen:
            local.append(t)
            seen.add(t["id"])
    return local[:8]


# ----------------------------- Торренты ----------------------------------- #

def _torrent_season(name: str) -> set[int] | None:
    """Какие сезоны заявляет раздача по имени. None — не указано (может быть
    любой бокс без маркировки). Варианты написания, встречающиеся на rutor/nyaa:
    S01, S01-05, [S01], Season 2, Season 2 Part 2, «Сезон 1», «1 сезон»,
    римские «I/II/III» (Mushoku Tensei III), «S2P1», «S3E12». Возвращает
    множество номеров сезонов (для диапазона S01-05 — {1..5})."""
    if not name:
        return None
    s = re.sub(r"\(.*?\)", "", name)  # годы в скобках не мешают
    seasons: set[int] = set()
    # S01 / S01-05 / S2P1 / S3E12 / [S01]
    for m in re.finditer(r"(?i)\bS(\d{1,2})(?:-S?(\d{1,2}))?(?:[EРP](\d{1,3}))?\b", s):
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        seasons.update(range(min(a, b), max(a, b) + 1))
    # «02x13-24 из 24» — сезон и диапазон серий (rutor так пишет вторые курсы).
    for m in re.finditer(r"(?i)\b(\d{1,2})x(\d{1,3})(?:-(\d{1,3}))?\b", s):
        season, start = int(m.group(1)), int(m.group(2))
        end = int(m.group(3) or m.group(2))
        if 1 <= season <= 30 and 0 <= start <= 200 and 0 <= end <= 200:
            seasons.add(season)
    # Season N / Season N Part N
    for m in re.finditer(r"(?i)\bSeason\s+(\d{1,2})(?:\s*,?\s*(\d{1,2}))?\b", s):
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        seasons.update(range(min(a, b), max(a, b) + 1))
    # «Сезон N» (рус.) — но не «1 сезон 2 часть», где «сезон» идёт после числа.
    for m in re.finditer(r"(?i)(?<!\d )(?<!\d)(?:Сезон|Season)\s+(\d{1,2})", s):
        seasons.add(int(m.group(1)))
    for m in re.finditer(r"(?i)\b(\d{1,2})\s+сезон", s):
        seasons.add(int(m.group(1)))
    # Римские номера (Mushoku Tensei III, «Часть IV») — только когда рядом нет
    # арабских (иначе «Сезон 1 (2019)» ложных римских не ловим).
    if not seasons:
        roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
                 "VIII": 8, "IX": 9, "X": 10}
        for word in re.findall(r"\b[IVX]{1,5}\b", s.upper()):
            if word in roman:
                seasons.add(roman[word])
    return seasons or None


_ROMAN_NUM = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
              "VIII": 8, "IX": 9, "X": 10}


def _torrent_part(name: str) -> set[int] | None:
    """Какая часть/курс сезона заявлена в имени раздачи.

    Варианты: «Season 1 Part 2», «2 часть», «Cour 2», «2-й курс», «S02P1»,
    а также rutor-разбивка по сериям «02x13-24 из 24» — там вторая часть
    начинается с 13-й серии. None — часть не указана (целый сезон).
    """
    if not name:
        return None
    s = re.sub(r"\(.*?\)", "", name)
    parts: set[int] = set()
    for m in re.finditer(r"(?i)\bS\d{1,2}P(\d{1,2})\b", s):
        parts.add(int(m.group(1)))
    for m in re.finditer(r"(?i)\bpart\s*(\d{1,2}|[IVX]{1,4})\b", s):
        raw = m.group(1).upper()
        parts.add(_ROMAN_NUM.get(raw, 0) if raw.isalpha() else int(raw))
    for m in re.finditer(r"(?i)(\d{1,2})\s*[-‐]?\s*(?:я|ой)?\s*част", s):
        parts.add(int(m.group(1)))
    for m in re.finditer(r"(?i)част\w*\s*(\d{1,2})", s):
        parts.add(int(m.group(1)))
    for m in re.finditer(r"(?i)\bcour\s*(\d{1,2})\b", s):
        parts.add(int(m.group(1)))
    for m in re.finditer(r"(?i)(\d{1,2})\s*[-‐]?\s*(?:й\s*)?курс", s):
        parts.add(int(m.group(1)))
    # «02x13-24 из 24»: диапазон в 12-13 серий = часть; 1-12 → 1, 13-24 → 2.
    for m in re.finditer(r"(?i)\b\d{1,2}x(\d{1,3})(?:-(\d{1,3}))?\b", s):
        start = int(m.group(1))
        end = int(m.group(2) or m.group(1))
        if 0 <= start <= 200 and 0 <= end <= 200 and end >= start and end - start <= 14:
            parts.add((start - 1) // 12 + 1 if start > 0 else 1)
    clean = {p for p in parts if 1 <= p <= 9}
    return clean or None


# Студии и типы озвучек, которые пишут в именах раздач (rutor — после «|»).
_VOICE_STUDIOS = (
    "AniLibria", "AniDUB", "AniStar", "AniPlague", "AniMedia", "AnimeVost",
    "StudioBand", "DreamCast", "Dream Cast", "Jaskier", "LostFilm", "HDrezka",
    "Кубик в Кубе", "Кириллица", "АМЕДИА", "AMEDIA", "Невафильм", "Первый канал",
    "Goblin", "Пучков", "NewStation", "Crunchyroll", "Netflix", "Wakanim",
    "JAM Club", "SHIZA Project", "Kansai", "Onibaku", "YakuSub",
    "ТО Дубляжная", "Дубляж", "Многоголосый", "Двухголосый", "Одноголосый",
    "Закадровый", "Любительский",
)


def _torrent_voice(name: str) -> list[str]:
    """Озвучки, заявленные в имени раздачи: студии и типы («Дубляж»).

    У rutor список идёт после вертикальной черты:
    «… WEBRip 1080p | D, L | StudioBand, AniLibria». Берём известные студии
    (они же дают «есть ли озвучка»), а хвост после «|» разбираем на имена,
    отбрасывая коды вроде «D», «L», «A».
    """
    if not name:
        return []
    hits: list[tuple[int, int, str]] = []
    for studio in _VOICE_STUDIOS:
        for m in re.finditer(re.escape(studio), name, re.I):
            hits.append((m.start(), m.end(), name[m.start():m.end()]))
    tail = name.rsplit("|", 1)[-1] if "|" in name else ""
    for piece in tail.split(","):
        piece = piece.strip()
        if not piece or len(piece) > 40:
            continue
        if re.search(r"(?i)\b(1080p|2160p|720p|BDRip|WEBRip|WEB-DL|HEVC|x264|x265|AVC|из \d+)\b", piece):
            continue
        pos = name.rfind(piece)
        if pos >= 0:
            hits.append((pos, pos + len(piece), piece))

    # Порядок — как в имени; пересечения решаем в пользу длинного совпадения
    # («ТО Дубляжная» важнее вложенного «Дубляж»).
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    found: list[str] = []
    seen: set[str] = set()
    taken: list[tuple[int, int]] = []
    for start, end, text in hits:
        if any(not (end <= s or start >= e) for s, e in taken):
            continue
        value = text.strip(" ,|")
        key = value.lower()
        if len(value) < 2 or key in seen:
            continue
        if re.fullmatch(r"[A-Za-zА-Яа-я]?[0-9]{2,4}p?", value, re.I):  # 1080p, 720
            continue
        if re.fullmatch(r"[A-Za-zА-Яа-я]{1,2}", value):  # D, L, A, P
            continue
        seen.add(key)
        taken.append((start, end))
        found.append(value)
    return found


def _torrent_year(name: str) -> int | None:
    """Год выпуска, заявленный в имени раздачи: «(1990)», «1990», «2019-2021».

    Берём первое правдоподобное четырёхзначное число 1888..next_year. Годы в
    скобках у rutor — основной маркер: по нему отличаем «Красотку» 1990 от
    ремейка. Разрешение (1080p/2160p) под шаблон не попадает, а номера
    сезонов короче четырёх цифр.
    """
    if not name:
        return None
    this_year = datetime.now(timezone.utc).year
    for m in re.finditer(r"(?<!\d)(18\d{2}|19\d{2}|20\d{2})(?!\d)", name):
        year = int(m.group(1))
        if 1888 <= year <= this_year + 2:
            return year
    return None


def _annotate_years(items: list[dict], want_year: int | None) -> None:
    """Проставить раздаче year и yearMatch — для сортировки и бейджа в UI."""
    for t in items:
        year = t.get("year")
        if not isinstance(year, int):
            year = _torrent_year(t.get("title") or "") or 0
            t["year"] = year
        t["yearMatch"] = bool(want_year and year == want_year)


_ORIGINAL_TITLE_CACHE: dict[str, tuple[float, str]] = {}
_ORIGINAL_TITLE_TTL_S = 6 * 3600


def _has_cyrillic(value: str) -> bool:
    return any("а" <= ch.lower() <= "я" for ch in value)


def _tmdb_original_title(tmdb_id: int | str, media_type: str) -> str:
    """Английское название из TMDB по id — с кешем на 6 часов.

    В карточке каталога `omdb` может быть не OMDB, а метаданными TMDB
    ({"source": "tmdb", "tmdbId": 114}) — тогда английского названия в строке
    нет, и его надо спросить у TMDB.
    """
    key = f"{media_type}:{tmdb_id}"
    hit = _ORIGINAL_TITLE_CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    if not TMDB.available():
        return ""
    kind = "tv" if media_type == "tv" else "movie"
    data = TMDB.request(f"/{kind}/{tmdb_id}", {"language": "ru-RU"}) or {}
    original = str(data.get("original_title") or data.get("original_name") or "").strip()
    if _has_cyrillic(original):
        original = ""
    _ORIGINAL_TITLE_CACHE[key] = (time.time() + _ORIGINAL_TITLE_TTL_S, original)
    return original


async def _original_title(row: dict | None) -> str:
    """Оригинальное (английское) название для запасного запроса к трекерам.

    «Красотка 1990» rutor не находит вовсе (поиск не склеивает имя и год),
    а «Pretty Woman» сразу отдаёт раздачи 1990 года. Название берём из
    `omdb.Title` (карточки OMDB), иначе — из TMDB по `tmdbId`.
    """
    if not row:
        return ""
    title = str(row.get("title") or "").strip()
    meta = row.get("omdb") or {}
    original = ""
    tmdb_id: int | str = ""
    media_type = "movie"
    if isinstance(meta, dict):
        original = str(meta.get("Title") or "").strip()
        tmdb_id = meta.get("tmdbId") or ""
        media_type = str(meta.get("mediaType") or "movie")
    if not tmdb_id:
        tmdb_id = row.get("tmdbId") or ""
    if not original and tmdb_id:
        original = await asyncio.to_thread(_tmdb_original_title, tmdb_id, media_type)
    if not original or original.lower() == title.lower():
        return ""
    return original


def _merge_torrents(base: list[dict], extra: list[dict]) -> list[dict]:
    """Склеить два поиска без дублей по magnet (запасной запрос даёт пересечения)."""
    seen = {t.get("magnet") for t in base if t.get("magnet")}
    merged = list(base)
    for t in extra:
        magnet = t.get("magnet")
        if magnet and magnet not in seen:
            seen.add(magnet)
            merged.append(t)
    return merged


async def _torrents_search(
    query: str,
    anime: bool = False,
    imdb_id: str = "",
    want_year: int | None = None,
    alt_query: str = "",
) -> list[dict]:
    """Поиск раздач с учётом года.

    Первый заход — как раньше, по названию. Если ни одна раздача не помечена
    нужным годом, пробуем по-другому:
      1) оригинальное (английское) название — «Pretty Woman» у rutor находит
         «Красотка / Pretty Woman (1990)», а «Красотка 1990» не находит ничего:
         поиск трекера не склеивает название с годом;
      2) «название год» — на случай трекеров, которые такое понимают.
    Найденное склеивается с первым ответом без дублей по magnet.
    """
    items = await _torrents_cached(query, anime, imdb_id)
    if not items:
        items = await _torrents_live(query, anime, imdb_id)
    if not want_year:
        return items
    _annotate_years(items, want_year)
    if any(t.get("yearMatch") for t in items):
        return items
    seen_queries = {query.strip().lower()}
    for candidate in (alt_query.strip(), f"{query} {want_year}".strip()):
        key = candidate.lower()
        if not candidate or key in seen_queries:
            continue
        seen_queries.add(key)
        extra = await _torrents_cached(candidate, anime, imdb_id)
        if not extra:
            extra = await _torrents_live(candidate, anime, imdb_id)
        if not extra:
            continue
        _annotate_years(extra, want_year)
        items = _merge_torrents(items, extra)
        if any(t.get("yearMatch") for t in items):
            break
    return items


def _title_season(ext_title: dict | None) -> int | None:
    """Сезон тайтла из Shikimori-имени (external title). «Season 2 Part 2» → 2,
    «Mushoku Tensei III» → 3; без маркера (первый сезон) → 1."""
    if not ext_title:
        return None
    en = ext_title.get("english") or ""
    if isinstance(en, list):
        en = " ".join(en)
    text = f"{en} {ext_title.get('name') or ''}"
    if not text.strip():
        return None
    m = re.search(r"(?i)\bSeason\s+(\d{1,2})", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\b([IVX]{1,5})\b", text.upper())
    if m and m.group(1) in _ROMAN_NUM:
        return _ROMAN_NUM[m.group(1)]
    # «Season 2» нет, римских нет — вероятно первый сезон (Shikimori его не маркирует).
    if "Season" in text or re.search(r"\bS\d", text, re.I):
        return None
    return 1


def _filter_torrents_by_season(items: list[dict], season: int) -> list[dict]:
    """Оставить раздачи, где выбранный сезон есть (или сезон не указан вовсе).

    Пак «S01-S03» подходит под любой из своих сезонов, «2 сезон» — только под
    второй; раздача без маркера может содержать что угодно, поэтому остаётся,
    но с seasonMatch=false и уходит ниже в сортировке.
    """
    kept: list[dict] = []
    for t in items:
        seasons = _torrent_season(t.get("title") or "")
        if seasons is None or season in seasons:
            t["seasonMatch"] = bool(seasons and season in seasons)
            kept.append(t)
    return kept


def _filter_torrents_by_part(items: list[dict], part: int) -> list[dict]:
    """Оставить раздачи выбранной части/курса; без метки части — тоже (внизу)."""
    kept: list[dict] = []
    for t in items:
        parts = _torrent_part(t.get("title") or "")
        if parts is None or part in parts:
            t["partMatch"] = bool(parts and part in parts)
            kept.append(t)
    return kept


def _rank_torrents(items: list[dict], want_season: int | None,
                   want_year: int | None = None,
                   want_part: int | None = None) -> list[dict]:
    """Сортировка раздач: сначала совпавший год, потом сезон, потом сиды.

    Год важнее сезона: «Красотка» (1990) и её ремейк/одноимённые фильмы
    приходят с одинаковым названием, и без года вверх лезла чужая картина.
    Раздача без года в имени считается «может быть» (ранг 1), с другим
    явным годом — вниз (ранг 2), но не скрывается.
    """
    def year_key(t: dict) -> int:
        if not want_year:
            return 0
        year = t.get("year") or 0
        if year == want_year:
            return 0
        return 1 if year == 0 else 2

    def season_key(t: dict) -> tuple:
        name = t.get("title") or ""
        st = _torrent_season(name)
        pt = _torrent_part(name)
        if want_season is None:
            season_rank = 0
        elif st is None:
            season_rank = 2
        elif want_season in st:
            season_rank = 0
        else:
            season_rank = 3
        if want_part is None:
            part_rank = 0
        elif pt is None:
            part_rank = 1
        elif want_part in pt:
            part_rank = 0
        else:
            part_rank = 2
        return (season_rank, part_rank, -(t.get("seeds") or 0))
    ranked = sorted(items, key=lambda t: (year_key(t), season_key(t)))
    # Подписи для UI: сезон, часть и заявленные озвучки.
    for t in ranked:
        name = t.get("title") or ""
        st = _torrent_season(name)
        pt = _torrent_part(name)
        t["part"] = sorted(pt)[0] if pt else 0
        t["partLabel"] = ", ".join(f"P{p}" for p in sorted(pt)) if pt else ""
        if st and not t.get("seasonLabel"):
            label = ", ".join(f"S{x:02d}" for x in sorted(st))
            if pt and len(st) == 1:
                label += " " + ", ".join(f"P{p}" for p in sorted(pt))
            t["seasonLabel"] = label
        voices = _torrent_voice(name)
        t["voice"] = voices
        t["voiceLabel"] = ", ".join(voices)
    # Чужие сезоны не скрываем полностью — просто уходят вниз; там могут быть
    # комплекты с перепутанной маркировкой, пользователь сам решит.
    return ranked


def _title_season_raw(title_id: str) -> int | None:
    """Сезон внешнего тайтла из сырого Shikimori-json (english/name)."""
    if not title_id.startswith("shi"):
        return None
    ext = CAT.run_sync(lambda: CAT.external_title(title_id))
    if not ext:
        return None
    raw = json.dumps(ext.get("omdb") or {}, ensure_ascii=False).lower()
    m = re.search(r"season\s*(\d{1,2})", raw)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return 1


def _title_imdb_id(title_id: str | None) -> str:
    if not title_id:
        return ""
    row = CAT.run_sync(lambda: CAT.title_row(title_id))
    if not row:
        return ""
    return str((row.get("omdb") or {}).get("imdbID", ""))


def tracker_query_for_title(title_id: str, title: str = "") -> tuple[str, bool]:
    """Запрос для трекеров: для shi-тайтлов — латинское имя франшизы без «Season N»."""
    if not title_id.startswith("shi"):
        return (title or "").strip(), False
    ext = get_external_title(title_id)
    if ext is None:
        return (title or "").strip(), True
    q = ext.get("english") or ""
    if isinstance(q, list):
        q = " ".join(q) if len(q) > 1 else (q[0] if q else "")
    if not str(q).strip():
        q = ext.get("title") or ""
    base = re.split(r"[:—«(]", str(q))[0].strip()
    base = re.sub(r"\s*(?:-?\s*[sS]eason\s*\d+|-\s*[sS]\d+)", "", base).strip()
    return (base if len(base) >= 4 else q, True)


async def _torrents_cached(query: str, anime: bool = False, imdb_id: str = "") -> list[dict]:
    norm_q = query.strip().lower()
    if not norm_q:
        return []
    r = get_redis()
    if r is None:
        return []
    try:
        raw = await r.get(f"nnir:torrents:{norm_q}")
        return json.loads(raw) if raw else []
    except Exception:
        return []


async def _torrents_live(query: str, anime: bool = False, imdb_id: str = "") -> list[dict]:
    items = await search_all_trackers(query, imdb_id=imdb_id, anime=anime)
    norm_q = query.strip().lower()
    if norm_q:
        r = get_redis()
        if r is not None:
            try:
                await r.set(f"nnir:torrents:{norm_q}", json.dumps(items, ensure_ascii=False),
                            ex=TORRENT_CACHE_TTL_S)
            except Exception:
                pass
    return items


@app.get("/api/torrents")
async def torrents(q: str = "", title_id: str = "", season: int = 0,
                   part: int = 0) -> list[dict]:
    query = q.strip()
    imdb_id = _title_imdb_id(title_id) if title_id else ""
    is_anime = False
    want_year: int | None = None
    alt_query = ""
    if not query and title_id:
        if title_id.startswith("shi"):
            query, is_anime = tracker_query_for_title(title_id)
        else:
            row = await CAT.title_row(title_id)
            if row:
                query = (row.get("title") or "").strip()
                category = row.get("category") or ""
                is_anime = category == "anime"
                # Год — только для фильмов (classic/rus): у сериалов в тайтле
                # год первого сезона, и пак последнего сезона считался бы «чужим».
                if category in {"classic", "rus"}:
                    want_year = int(row.get("year") or 0) or None
                    alt_query = await _original_title(row)
    items = await _torrents_search(query, is_anime, imdb_id, want_year, alt_query)
    # Сезон может выбрать пользователь (чипы S01/S02 на странице тайтла) —
    # тогда он главнее сезона из внешнего тайтла и жёстко режет выдачу.
    user_season = season if 1 <= season <= 99 else None
    want_season = user_season or (
        _title_season_raw(title_id) if title_id.startswith("shi") else None
    )
    if user_season:
        items = _filter_torrents_by_season(items, user_season)
    user_part = part if 1 <= part <= 9 else None
    if user_part:
        items = _filter_torrents_by_part(items, user_part)
    return _rank_torrents(items, want_season, want_year, user_part)


class TorrentPeekIn(BaseModel):
    magnet: str = Field(min_length=8)


@app.post("/api/torrents/peek")
async def torrent_peek(body: TorrentPeekIn) -> dict:
    """Содержимое раздачи: aria2 живёт в data, здесь только кеш на сутки."""
    magnet = body.magnet.strip()
    cached = DATA.peek_get(magnet)
    if cached is not None and isinstance(cached, dict) and "name" in cached:
        return {"cached": True, **cached}
    try:
        peek = await asyncio.to_thread(DATA.torrent_peek, magnet)
    except DATA.DataError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, e.message)
    try:
        DATA.peek_put(magnet, peek)
    except DATA.DataError:
        pass
    return {"cached": False, **peek}


# ------------------------------- Заказы ----------------------------------- #


class OrderIn(BaseModel):
    title_id: str = Field(alias="titleId")
    episode: int = Field(ge=1, default=1)
    magnet: str = ""

    class Config:
        populate_by_name = True


class ApproveIn(BaseModel):
    magnet: str = ""


async def _all_torrent_cache() -> list[list[dict]]:
    """Все закешированные списки раздач — чтобы найти размер выбранного magnet."""
    r = get_redis()
    if r is None:
        return []
    try:
        keys = await r.keys("nnir:torrents:*")
        out: list[list[dict]] = []
        for k in keys[:200]:
            raw = await r.get(k)
            if raw:
                out.append(json.loads(raw))
        return out
    except Exception:
        return []


@app.post("/api/orders")
async def order_torrent(body: OrderIn, request: Request) -> dict:
    """Заказ: ищем раздачу, создаём запись в data, качает уже data-воркер."""
    user = await current_user(request)
    title_id = body.title_id
    row = await CAT.title_row(title_id)
    if row is not None:
        run_title = row.get("title") or title_id
    else:
        ext = get_external_title(title_id)
        if ext is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
        run_title = ext.get("title") or title_id

    imdb_id = _title_imdb_id(title_id)
    track_q, is_anime = tracker_query_for_title(title_id, run_title)
    want_year: int | None = None
    alt_query = ""
    if row is not None and (row.get("category") or "") in {"classic", "rus"}:
        want_year = int(row.get("year") or 0) or None
        alt_query = await _original_title(row)
    items = await _torrents_search(track_q, is_anime, imdb_id, want_year, alt_query)
    if not items:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нет раздач на трекерах — заказ не создан.")

    want_season = _title_season_raw(title_id) if title_id.startswith("shi") else None
    items = _rank_torrents(items, want_season, want_year)

    chosen = body.magnet.strip()
    if chosen:
        best = next((t for t in items if t.get("magnet") == chosen), None)
        if best is None:
            size_cache = 0
            for cached_list in await _all_torrent_cache():
                for t in cached_list:
                    if t.get("magnet") == chosen:
                        size_cache = t.get("sizeBytes") or 0
                        break
            best = {"magnet": chosen, "source": "", "title": run_title,
                    "sizeBytes": size_cache, "seeds": 0, "tracker": "", "trackerName": ""}
        force_pending = not bool(user.get("isAdmin"))
    else:
        def _season_ok(t: dict) -> bool:
            if want_season is None:
                return True
            st = _torrent_season(t.get("title") or "")
            return st is None or want_season in st

        def _year_ok(t: dict) -> bool:
            if want_year is None:
                return True
            year = t.get("year") or 0
            return year in (0, want_year)  # 0 — год не указан, может быть тот самый

        ok_items = [t for t in items if _season_ok(t) and _year_ok(t)]
        if not ok_items:
            # Год известен, но раздач с ним нет — не отказываем в заказе,
            # а берём лучшую из остальных (пользователь видит год в списке).
            ok_items = [t for t in items if _year_ok(t)] or items
        best = max(ok_items, key=lambda t: t.get("seeds", 0))
        force_pending = (not user.get("isAdmin")) and (best.get("sizeBytes") or 0) >= HEAVY_SIZE_BYTES

    alternatives = [
        {k: t.get(k, "") for k in ("tracker", "trackerName", "title", "size", "seeds", "magnet")}
        for t in items if t.get("magnet") and t["magnet"] != best.get("magnet")
    ][:6]

    heavy = (best.get("sizeBytes") or 0) >= HEAVY_SIZE_BYTES
    awaiting = heavy or force_pending
    payload = {
        "id": "d-" + secrets.token_hex(8),
        "userId": user["id"],
        "titleId": title_id,
        "title": best.get("title") or run_title,
        "episode": body.episode,
        "source": best.get("source", ""),
        "magnet": best.get("magnet", ""),
        "status": "pending_approval" if awaiting else "queued",
        "torrentSize": best.get("sizeBytes") or 0,
        "alternatives": alternatives,
    }
    # Заказ — домен мозга (nnir_core), задача — домен data (nnir_media).
    await CAT.insert_order(payload)
    try:
        order = DATA.create_order(payload)
    except DATA.DataError as e:
        raise HTTPException(e.status if e.status < 500 else status.HTTP_502_BAD_GATEWAY, e.message)

    try:
        DATA.log_activity(user["id"], "order", title_id, (best.get("title") or "")[:80])
    except DATA.DataError as e:
        log.warning("активность не записана: %s", e.message)

    return {"order": order, "started": not awaiting, "awaiting": awaiting}


@app.post("/api/admin/orders/{order_id}/approve")
async def admin_approve(order_id: str, body: ApproveIn, request: Request) -> dict:
    """Одобрить тяжёлый заказ → в очередь (можно подменить magnet аналогом)."""
    await admin_user(request)
    patch: dict[str, Any] = {"status": "queued"}
    if body.magnet.strip():
        patch["magnet"] = body.magnet.strip()
    await CAT.update_order(order_id, patch)
    try:
        order = DATA.patch_order(order_id, patch)
    except DATA.DataError as e:
        raise HTTPException(e.status if e.status < 500 else status.HTTP_502_BAD_GATEWAY, e.message)
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден или не ждёт одобрения.")
    return {"order": order, "started": True}


@app.post("/api/admin/orders/{order_id}/reject")
async def admin_reject(order_id: str, request: Request) -> dict:
    await admin_user(request)
    await CAT.update_order(order_id, {"status": "rejected"})
    try:
        order = DATA.patch_order(order_id, {"status": "rejected"})
    except DATA.DataError as e:
        raise HTTPException(e.status if e.status < 500 else status.HTTP_502_BAD_GATEWAY, e.message)
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    return {"order": order, "rejected": True}


# ------------------- Ручная раздача: magnet или .torrent -------------------- #


def _bdecode_at(raw: bytes, pos: int):
    """Минимальный bencode: значение с позиции и позиция после него."""
    ch = raw[pos:pos + 1]
    if ch == b"i":
        end = raw.index(b"e", pos)
        return int(raw[pos + 1:end]), end + 1
    if ch == b"l":
        pos += 1
        out: list = []
        while raw[pos:pos + 1] != b"e":
            value, pos = _bdecode_at(raw, pos)
            out.append(value)
        return out, pos + 1
    if ch == b"d":
        pos += 1
        out: dict = {}
        while raw[pos:pos + 1] != b"e":
            key, pos = _bdecode_at(raw, pos)
            value, pos = _bdecode_at(raw, pos)
            out[key] = value
        return out, pos + 1
    colon = raw.index(b":", pos)
    size = int(raw[pos:colon])
    start = colon + 1
    return raw[start:start + size], start + size


def torrent_info(raw: bytes) -> dict:
    """Имя, размер, трекеры и infohash из .torrent (bencode).

    Infohash считается по ровно тем байтам info-словаря, что лежат в файле —
    поэтому ищем «4:info» и берём span до конца значения, а не пересобираем
    словарь (порядок ключей мог быть не тот).
    """
    marker = raw.find(b"4:info")
    if marker < 0:
        raise ValueError("это не .torrent (нет словаря info)")
    start = marker + len(b"4:info")
    info, end = _bdecode_at(raw, start)
    if not isinstance(info, dict):
        raise ValueError("битый .torrent: info не словарь")
    digest = hashlib.sha1(raw[start:end]).hexdigest()
    name = (info.get(b"name") or b"").decode("utf-8", "ignore").strip()
    size = info.get(b"length")
    if not size:
        size = sum(int(f.get(b"length") or 0) for f in (info.get(b"files") or []))
    trackers: list[str] = []
    try:
        top, _ = _bdecode_at(raw, 0)
        if isinstance(top, dict):
            if top.get(b"announce"):
                trackers.append(top[b"announce"].decode("utf-8", "ignore"))
            for tier in top.get(b"announce-list") or []:
                for tr in tier:
                    trackers.append(tr.decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001 — трекеры не критичны, magnet без них тоже работает
        pass
    trackers = list(dict.fromkeys(trackers))  # announce и announce-list часто дублируются
    return {"name": name, "size": int(size or 0), "infohash": digest, "trackers": trackers}


def torrent_magnet(info: dict) -> str:
    """magnet: по infohash + имя + трекеры из файла (aria2 подхватит метаданные)."""
    dn = urllib.parse.quote(info.get("name") or "release")
    parts = [f"magnet:?xt=urn:btih:{info['infohash']}", f"dn={dn}"]
    for tr in dict.fromkeys(info.get("trackers") or []):
        parts.append("tr=" + urllib.parse.quote(tr, safe=""))
    return "&".join(parts)


class ManualOrderIn(BaseModel):
    title_id: str = Field(alias="titleId")
    magnet: str = ""
    name: str = ""
    # Админ добавляет раздачу осознанно — по умолчанию сразу в загрузку.
    start: bool = True

    class Config:
        populate_by_name = True


async def _queue_manual_order(user: dict, title_id: str, magnet: str,
                              title: str, size: int, start: bool = True) -> dict:
    """Ручная раздача: сразу в загрузку или в очередь на одобрение."""
    title_id = title_id.strip()
    row = await CAT.title_row(title_id) if title_id else None
    run_title = (row or {}).get("title") or ""
    if not run_title:
        ext = get_external_title(title_id) if title_id else None
        if ext is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
        run_title = ext.get("title") or title_id
    payload = {
        "id": "d-" + secrets.token_hex(8),
        "userId": user["id"],
        "titleId": title_id,
        "title": (title.strip() or run_title)[:300],
        "episode": 1,
        "source": "manual",
        "magnet": magnet,
        "status": "queued" if start else "pending_approval",
        "torrentSize": int(size or 0),
        "alternatives": [],
    }
    await CAT.insert_order(payload)
    try:
        order = DATA.create_order(payload)
    except DATA.DataError as e:
        raise HTTPException(e.status if e.status < 500 else status.HTTP_502_BAD_GATEWAY, e.message)
    try:
        DATA.log_activity(user["id"], "order", title_id, "вручную: " + payload["title"][:70])
    except DATA.DataError:
        pass
    return {"order": order, "awaiting": not start}


@app.post("/api/admin/orders/manual")
async def admin_order_manual(body: ManualOrderIn, request: Request) -> dict:
    """Добавить раздачу по magnet-ссылке (только админ, чужим — 404)."""
    user = await admin_user(request)
    magnet = body.magnet.strip()
    if not magnet.lower().startswith("magnet:?xt=urn:btih:"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Нужна magnet-ссылка вида magnet:?xt=urn:btih:…")
    return await _queue_manual_order(user, body.title_id, magnet, body.name, 0, body.start)


@app.post("/api/admin/orders/torrent")
async def admin_order_torrent(request: Request, title_id: str = "", name: str = "",
                              start: int = 1) -> dict:
    """Добавить раздачу .torrent-файлом: тело запроса — сам файл (до 4 МБ)."""
    user = await admin_user(request)
    raw = await request.body()
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Пустой файл")
    if len(raw) > 4_000_000:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, ".torrent больше 4 МБ")
    try:
        info = torrent_info(raw)
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))
    except Exception:  # noqa: BLE001 — битый bencode
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Не удалось разобрать .torrent")
    magnet = torrent_magnet(info)
    return await _queue_manual_order(user, title_id, magnet,
                                     name or info.get("name") or "", info.get("size") or 0,
                                     bool(start))


# --------------------------- Ночное наполнение ---------------------------- #


def _slugify(text: str, year: int = 0) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", translit_ru_to_lat(text).lower()).strip("-")
    if not out:
        out = "title"
    return f"{out}-{year}" if year else out


def _unique_title_id(existing: set[str], title: str, year: int) -> str:
    base = _slugify(title, year)
    candidate = base
    n = 2
    while candidate in existing:
        candidate = f"{base}-{n}"
        n += 1
    existing.add(candidate)
    return candidate


async def run_discovery(*, max_new: int | None = None, page_offset: int | None = None) -> dict:
    """Прогон наполнения: запросы → новые тайтлы в data, дедупликация двухуровневая."""
    limit = DISCOVER_MAX_NEW if max_new is None else max_new
    offset = page_offset if page_offset is not None else 1 + (datetime.now().timetuple().tm_yday % 3)

    async with _discover_lock:
        run_id = await CAT.run_start()
        queries = DISC.available_queries()
        per_query = max(2, -(-limit // max(1, len(queries)))) if limit else 0
        titles_now = await CAT.titles()
        existing = {t["id"] for t in titles_now}
        seen_pairs = {((t.get("title") or "").strip().lower(), int(t.get("year") or 0)) for t in titles_now}
        found = added = skipped = 0
        errors: list[str] = []
        new_ids: list[str] = []

        for query in queries:
            added_before = added
            try:
                candidates = await asyncio.to_thread(DISC.fetch, query, offset)
            except Exception as exc:
                errors.append(f"{query['name']}: {type(exc).__name__}")
                continue
            found += len(candidates)
            seen = await CAT.seen_list(query["source"])

            for cand in candidates:
                if added >= limit or (per_query and added - added_before >= per_query):
                    break
                source_id = (cand.get("source_id") or "").strip()
                title = (cand.get("title") or "").strip()
                try:
                    year = int(cand.get("year") or 0)
                except (TypeError, ValueError):
                    year = 0
                if not source_id:
                    continue
                if source_id in seen:
                    skipped += 1
                    continue
                if not title or year < DISCOVER_MIN_YEAR:
                    await CAT.seen_put(query["source"], source_id, status="rejected", query=query["name"])
                    seen[source_id] = "rejected"
                    skipped += 1
                    continue
                if (title.lower(), year) in seen_pairs:
                    await CAT.seen_put(query["source"], source_id, status="seen", query=query["name"])
                    seen[source_id] = "seen"
                    skipped += 1
                    continue

                title_id = _unique_title_id(existing, title, year)
                poster = ""
                if cand.get("poster_url"):
                    poster = await asyncio.to_thread(_download_poster, cand["poster_url"], f"title:{title_id}")
                item = {
                    "id": title_id, "title": title, "year": year,
                    "genre": cand.get("genre") or "", "rating": float(cand.get("rating") or 0),
                    "category": cand.get("category") or "classic",
                    "description": cand.get("description") or "",
                    "poster": poster or (cand.get("poster_url") or ""),
                    "duration": cand.get("duration"), "seasons": cand.get("seasons"),
                    "cast": cand.get("cast") or [], "tags": cand.get("tags") or [],
                    "imdbId": cand.get("imdb_id") or "",
                    "tmdbId": str(cand.get("tmdb_id") or ""),
                    "kpId": str(cand.get("kp_id") or ""),
                    "shikimoriId": str(cand.get("shikimori_id") or ""),
                }
                try:
                    await CAT.upsert_titles([item])
                except DATA.DataError as e:
                    errors.append(f"{query['name']}: {e.message[:60]}")
                    continue
                await CAT.seen_put(query["source"], source_id, title_id=title_id, status="added", query=query["name"])
                seen[source_id] = "added"
                seen_pairs.add((title.lower(), year))
                added += 1
                new_ids.append(title_id)

            await CAT.run_update(run_id, queries=len(queries), found=found, added=added,
                            skipped=skipped, errors="; ".join(errors)[:1000])
            await asyncio.sleep(0.4)

        enriched = 0
        for title_id in new_ids:
            try:
                if await refresh_single(title_id):
                    enriched += 1
            except Exception:
                continue

        await CAT.run_update(run_id, queries=len(queries), found=found, added=added, skipped=skipped,
                        errors="; ".join(errors)[:1000], finished_at=now_iso())
        return {"run": run_id, "queries": len(queries), "found": found, "added": added,
                "skipped": skipped, "enriched": enriched, "page_offset": offset, "errors": errors}


async def _discover_background(limit: int | None) -> None:
    try:
        result = await run_discovery(max_new=limit)
        log.info("наполнение: добавлено %s из %s", result.get("added"), result.get("found"))
    except Exception as exc:
        log.error("наполнение упало: %s", exc)


async def _nightly_discovery() -> None:
    if DISCOVER_START_DELAY:
        await asyncio.sleep(DISCOVER_START_DELAY)
    while True:
        now = datetime.now()
        next_run = now.replace(hour=DISCOVER_HOUR, minute=random.randint(0, 59), second=0, microsecond=0)
        if next_run <= now:
            next_run = next_run + timedelta(days=1)
        await asyncio.sleep((next_run - now).total_seconds())
        try:
            await _discover_background(None)
        except Exception as exc:
            log.error("ночное наполнение: %s", exc)


@app.post("/api/discover/run")
async def discover_run(request: Request, limit: int = Query(default=0, ge=0, le=500)) -> dict:
    await admin_user(request)
    asyncio.get_running_loop().create_task(_discover_background(limit or None))
    return {"started": True, "note": "наполнение идёт в фоне — статус в /api/discover/status"}


@app.get("/api/discover/status")
async def discover_status(request: Request) -> dict:
    await admin_user(request)
    return {
        "runs": CAT.run_sync(lambda: CAT.runs(10)) or [],
        "seen": CAT.run_sync(CAT.seen_stats) or {},
        "data": DATA.alive(),
    }


# ------------------------------- Служебное -------------------------------- #


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "nnir-brain",
        "time": now_iso(),
        "data": DATA.alive(),
        "redis": "configured" if REDIS_URL else "off",
    }


@app.on_event("startup")
async def startup() -> None:
    global _main_loop
    _main_loop = asyncio.get_event_loop()
    # Прогреваем снимок каталога и держим его свежим: /api/titles, жанры и
    # поиск читают память, в базу ходит только эта задача.
    if core_db.available():
        try:
            rows = await core_db.titles()
            global _titles_cache
            with _titles_lock:
                _titles_cache = (time.time(), rows)
            log.info("каталог: снимок загружен (%d тайтлов)", len(rows))
        except Exception as exc:  # noqa: BLE001
            log.warning("каталог: первый снимок не удался (%s)", exc)
        _main_loop.create_task(_titles_refresher())
    if not DATA.alive():
        log.warning("data-сервис недоступен по %s — проверьте NNIR_DATA_URL/NNIR_DATA_TOKEN",
                    os.environ.get("NNIR_DATA_URL"))
    if OMDB_KEY or TMDB.available():
        _main_loop.create_task(_periodic_omdb_refresh())
        _main_loop.create_task(_refresh_all_guarded())
    if DISCOVER_ENABLED:
        _main_loop.create_task(_nightly_discovery())
    if STATS_ENABLED and core_db.available():
        try:
            await asyncio.wait_for(core_db.ensure_stats_schema(), timeout=10)
        except Exception as exc:  # noqa: BLE001 — без таблицы просто не будет истории
            log.warning("статистика: схему создать не удалось (%s)", exc)
        _main_loop.create_task(_stats_collector())
    log.info("мозг запущен: data=%s redis=%s", os.environ.get("NNIR_DATA_URL"), bool(REDIS_URL))



# ------------------- Свой домен: избранное, комментарии, прогресс ------------ #
#
# Шаг 4 разделения (docs/ARCH-SPLIT.md): эти таблицы принадлежат мозгу, он читает
# и пишет их сам через asyncpg, без похода в data. Ответы повторяют прежний
# контракт один в один, поэтому фронт и nginx трогать не пришлось — поменялся
# только upstream.

COOKIE_NAME = os.environ.get("NNIR_COOKIE", "nnir_token")
ADMIN_EMAIL = os.environ.get("NNIR_ADMIN_EMAIL", "").strip().lower()


def _iso(dt) -> str:
    """Время в ISO-8601 с Z — как отдавал data (nowISO)."""
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return (request.cookies.get(COOKIE_NAME) or "").strip()


async def _session_user(request: Request) -> dict:
    if not core_db.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "База мозга не подключена")
    user = await core_db.user_by_token(_token(request))
    if user is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Требуется авторизация (Bearer-токен или cookie сессии).",
        )
    if user.get("banned"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Аккаунт заблокирован администратором.")
    return user


@app.get("/api/favorites")
async def favorites(request: Request) -> dict:
    user = await _session_user(request)
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT title_id FROM favorites WHERE user_id = $1 ORDER BY created_at DESC",
            user["id"],
        )
    return {"ids": [r["title_id"] for r in rows]}


@app.post("/api/titles/{title_id}/like")
async def like(title_id: str, request: Request) -> dict:
    user = await _session_user(request)
    # Лайкать можно и внешний тайтл (tt…/shi… из поиска), поэтому проверяем обе таблицы.
    if not await core_db.title_exists(title_id) and not await core_db.external_title_exists(title_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    async with (await core_db.pool()).acquire() as con:
        async with con.transaction():
            was = await con.fetchval(
                "SELECT EXISTS(SELECT 1 FROM favorites WHERE user_id=$1 AND title_id=$2)",
                user["id"],
                title_id,
            )
            if was:
                await con.execute(
                    "DELETE FROM favorites WHERE user_id=$1 AND title_id=$2", user["id"], title_id
                )
            else:
                await con.execute(
                    "INSERT INTO favorites (user_id, title_id, created_at) VALUES ($1,$2,now())",
                    user["id"],
                    title_id,
                )
            likes = await con.fetchval("SELECT COUNT(*) FROM favorites WHERE title_id=$1", title_id)
    if not was:
        await core_db.log_activity(user["id"], "favorite", title_id, "")
    return {"liked": not was, "likes": likes}


@app.get("/api/comments")
async def comments(title: str = "") -> list[dict]:
    if not core_db.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "База мозга не подключена")
    title = title.strip()
    q = (
        "SELECT id, title_id, author_id, author_name, author_color, text, created_at, likes"
        " FROM comments"
    )
    args: list = []
    if title:
        q += " WHERE title_id = $1"
        args.append(title)
    q += " ORDER BY created_at DESC"
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(q, *args)
    return [
        {
            "id": r["id"],
            "titleId": r["title_id"],
            "authorId": r["author_id"],
            "authorName": r["author_name"],
            "authorColor": r["author_color"],
            "text": r["text"],
            "createdAt": _iso(r["created_at"]),
            "likes": r["likes"],
        }
        for r in rows
    ]


@app.post("/api/comments")
async def add_comment(request: Request, title_id: str = Query("")) -> dict:
    user = await _session_user(request)
    title_id = title_id.strip()
    if not title_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Нужен параметр ?title_id=")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Ожидается JSON: text")
    text = (payload.get("text") or "").strip()
    if not text or len(text) > 1000:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Комментарий: от 1 до 1000 символов")
    if not await core_db.title_exists(title_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    cid = "c-" + secrets.token_hex(4)
    async with (await core_db.pool()).acquire() as con:
        await con.execute(
            "INSERT INTO comments (id, title_id, author_id, author_name, author_color, text, created_at, likes)"
            " VALUES ($1,$2,$3,$4,$5,$6,now(),0)",
            cid,
            title_id,
            user["id"],
            user["name"],
            user["avatar_color"],
            text,
        )
    return {
        "id": cid,
        "titleId": title_id,
        "authorId": user["id"],
        "authorName": user["name"],
        "authorColor": user["avatar_color"],
        "text": text,
        "createdAt": _iso(datetime.now(timezone.utc)),
        "likes": 0,
    }


@app.get("/api/watch")
async def watch_list(request: Request) -> list[dict]:
    user = await _session_user(request)
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT title_id, progress, episode, position, duration, updated_at"
            " FROM watch_progress WHERE user_id = $1 ORDER BY updated_at DESC LIMIT 8",
            user["id"],
        )
    return [
        {
            "titleId": r["title_id"],
            "progress": r["progress"],
            "episode": r["episode"],
            "position": r["position"],
            "duration": r["duration"],
            "updatedAt": _iso(r["updated_at"]),
        }
        for r in rows
    ]


@app.post("/api/watch")
async def watch_save(request: Request) -> dict:
    user = await _session_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Ожидается JSON: titleId, progress, episode, position, duration",
        )
    title_id = (body.get("titleId") or "").strip()
    progress = int(body.get("progress") or 0)
    episode = int(body.get("episode") or 0)
    position = int(body.get("position") or 0)
    duration = int(body.get("duration") or 0)
    if progress < 0 or progress > 100 or episode < 1 or position < 0 or duration < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Некорректные значения прогресса")
    if not await core_db.title_exists(title_id) and not await core_db.external_title_exists(title_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тайтл не найден")
    async with (await core_db.pool()).acquire() as con:
        await con.execute(
            "INSERT INTO watch_progress (user_id, title_id, progress, episode, position, duration, updated_at)"
            " VALUES ($1,$2,$3,$4,$5,$6,now())"
            " ON CONFLICT (user_id, title_id) DO UPDATE SET progress = EXCLUDED.progress,"
            " episode = EXCLUDED.episode, position = EXCLUDED.position,"
            " duration = EXCLUDED.duration, updated_at = now()",
            user["id"],
            title_id,
            progress,
            episode,
            position,
            duration,
        )
    await core_db.log_activity(user["id"], "watch", title_id, "")
    return {"ok": True}


@app.get("/api/activity")
async def activity_list(request: Request) -> list[dict]:
    user = await _session_user(request)
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(
            "SELECT type, title_id, detail, created_at FROM activity"
            " WHERE user_id = $1 ORDER BY created_at DESC, id DESC LIMIT 50",
            user["id"],
        )
    return [
        {"type": r["type"], "titleId": r["title_id"], "detail": r["detail"], "createdAt": _iso(r["created_at"])}
        for r in rows
    ]


@app.post("/api/activity")
async def activity_log(request: Request) -> dict:
    user = await _session_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Ожидается JSON: type, titleId, detail")
    kind = body.get("type") or ""
    if kind not in ("watch", "order", "favorite", "magnet"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "type: watch|order|favorite|magnet")
    detail = (body.get("detail") or "")[:120]
    await core_db.log_activity(user["id"], kind, body.get("titleId") or "", detail)
    return {"ok": True}



# ----------------------------- Авторизация ---------------------------------- #
#
# Переехала из data (шаг 4). Формат паролей — pbkdf2-sha256 100k, как в Go-версии:
# существующие пользователи входят со своими прежними паролями. Сессии остаются в
# таблице sessions nnir_core, поэтому старые токены продолжают работать, а data
# до переезда стриминга видит их в той же таблице.

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
RESERVED_TLD = {"local", "test", "invalid", "localhost", "example"}
COOKIE_MAX_AGE = 30 * 24 * 3600

# Коды подтверждения живут в памяти процесса 10 минут (демо: код возвращается в
# ответе, письма не отправляются).
_reg_codes: dict[str, dict] = {}


def _valid_email(email: str) -> bool:
    if not EMAIL_RE.match(email):
        return False
    tld = email.rsplit(".", 1)[-1].lower()
    return tld not in RESERVED_TLD


def _user_dto(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "avatarColor": row["avatar_color"],
        "isAdmin": bool(row["is_admin"]),
    }


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, path="/", httponly=True, samesite="lax"
    )


async def _json_body(request: Request, fields: str) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Ожидается JSON: {fields}")
    if not isinstance(body, dict):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Ожидается JSON: {fields}")
    return body


@app.post("/api/auth/register")
async def register(request: Request) -> dict:
    body = await _json_body(request, "name, email, password")
    email = str(body.get("email") or "").strip().lower()
    name = str(body.get("name") or "").strip()
    password = str(body.get("password") or "")
    if not 1 <= len(name) <= 60:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Имя: от 1 до 60 символов")
    if not _valid_email(email):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Проверьте email: адрес не похож на настоящий"
        )
    if not 6 <= len(password) <= 128:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Пароль: от 6 до 128 символов")
    if await core_db.user_by_email(email):
        raise HTTPException(status.HTTP_409_CONFLICT, "Такой email уже зарегистрирован.")

    code = f"{secrets.randbelow(900000) + 100000}"
    now = time.time()
    # Чистим просроченные, чтобы реестр не рос.
    for key in [k for k, v in _reg_codes.items() if v["expires"] < now]:
        _reg_codes.pop(key, None)
    _reg_codes[email] = {
        "code": code,
        "name": name,
        "email": email,
        "password": password,
        "expires": now + 600,
    }
    return {"code": code}


@app.post("/api/auth/verify")
async def verify(request: Request, response: Response) -> dict:
    body = await _json_body(request, "code")
    code = str(body.get("code") or "").strip()
    now = time.time()
    match = next(
        (v for v in _reg_codes.values() if v["code"] == code and v["expires"] > now), None
    )
    if match is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный или истёкший код.")

    password_hash = PASSWD.hash_password(match["password"])
    user_id = PASSWD.random_token("u-", 8)
    is_admin = await core_db.count_users() == 0 or (
        ADMIN_EMAIL != "" and ADMIN_EMAIL == match["email"]
    )
    try:
        await core_db.create_user(
            user_id, match["name"], match["email"], password_hash,
            PASSWD.pick_color(match["name"]), is_admin,
        )
    except Exception as exc:  # noqa: BLE001 — уникальность email проверяем кодом ответа
        log.warning("регистрация: %s", exc)
        raise HTTPException(status.HTTP_409_CONFLICT, "Такой email уже зарегистрирован.")

    token = PASSWD.random_token("tok-", 24)
    await core_db.create_session(token, user_id)
    _reg_codes.pop(match["email"], None)

    user = {
        "id": user_id,
        "name": match["name"],
        "email": match["email"],
        "avatar_color": PASSWD.pick_color(match["name"]),
        "is_admin": is_admin,
    }
    _set_cookie(response, token)
    return {"user": _user_dto(user), "token": token}


@app.post("/api/auth/login")
async def login(request: Request, response: Response) -> dict:
    body = await _json_body(request, "email, password")
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    user = await core_db.user_by_email(email)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Аккаунт с такой почтой не найден.")
    if not PASSWD.verify_password(password, user["password_hash"] or ""):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный пароль.")
    if user["banned"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Аккаунт заблокирован администратором.")

    token = PASSWD.random_token("tok-", 24)
    await core_db.create_session(token, user["id"])
    _set_cookie(response, token)
    return {"user": _user_dto(user), "token": token}


@app.post("/api/auth/logout")
async def logout(request: Request, response: Response) -> dict:
    token = _token(request)
    if token:
        await core_db.delete_session(token)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
async def auth_me(request: Request) -> dict:
    return _user_dto(await _session_user(request))



# ------------------------------- Заказы ------------------------------------- #
#
# Чтение и отмена заказов переехали в мозг (шаг 5): строки лежат в nnir_core,
# создание по-прежнему идёт через data (POST /api/orders → /internal/orders),
# потому что именно data ставит задачу в свою очередь и качает.

ORDER_COLUMNS = """
    SELECT o.id, o.user_id, COALESCE(u.name,'') AS user_name, COALESCE(u.email,'') AS user_email,
           o.title_id, o.title, o.episode, o.source, o.magnet, o.status, o.progress,
           o.file_path, o.file_size, o.preview, o.error, o.created_at, o.updated_at,
           o.alternatives, o.torrent_size, o.files, o.media_info
    FROM orders o LEFT JOIN users u ON u.id = o.user_id
"""


def _jsonish(value, fallback):
    """jsonb из asyncpg приходит строкой; пустое значение — заглушка."""
    if value in (None, "", b""):
        return fallback
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _order_dto(r) -> dict:
    dto = {
        "id": r["id"],
        "userId": r["user_id"],
        "userName": r["user_name"],
        "userEmail": r["user_email"],
        "titleId": r["title_id"],
        "title": r["title"],
        "episode": r["episode"],
        "source": r["source"] or "",
        "magnet": r["magnet"] or "",
        "status": r["status"],
        "progress": float(r["progress"] or 0),
        # Только имя файла: абсолютный путь выдаёт структуру диска.
        "filePath": os.path.basename(r["file_path"] or ""),
        "fileSize": int(r["file_size"] or 0),
        "preview": r["preview"] or "",
        "error": r["error"] or "",
        "createdAt": _iso(r["created_at"]),
        "updatedAt": _iso(r["updated_at"]),
        "alternatives": _jsonish(r["alternatives"], []),
        "torrentSize": int(r["torrent_size"] or 0),
        "files": _jsonish(r["files"], []),
    }
    if r["media_info"] not in (None, "", b""):
        dto["mediaInfo"] = _jsonish(r["media_info"], {})
    return dto


async def _merge_task_state(items: list[dict]) -> list[dict]:
    """Подмешать состояние задач из data: прогресс и статус живут там.

    Строка заказа хранит только то, что создал мозг (кто, что, статус
    модерации); качает и обновляет прогресс data — она источник правды.
    """
    if not items:
        return items
    ids = [o["id"] for o in items]
    try:
        tasks = await asyncio.to_thread(DATA.tasks, ids)
    except Exception as exc:  # noqa: BLE001 — data может быть недоступна
        log.warning("заказы: состояние задач не получено (%s)", exc)
        return items
    state = {t.get("id"): t for t in tasks if t.get("id")}
    for o in items:
        t = state.get(o["id"])
        if not t:
            continue
        o["status"] = t.get("status") or o["status"]
        o["progress"] = float(t.get("progress") or 0)
        if t.get("filePath"):
            o["filePath"] = t["filePath"]
        if t.get("fileSize"):
            o["fileSize"] = t["fileSize"]
        if t.get("preview"):
            o["preview"] = t["preview"]
        if t.get("error"):
            o["error"] = t["error"]
        if t.get("mediaInfo"):
            o["mediaInfo"] = t["mediaInfo"]
    return items


@app.get("/api/orders")
async def my_orders(request: Request) -> list[dict]:
    user = await _session_user(request)
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(
            ORDER_COLUMNS + " WHERE o.user_id = $1 ORDER BY o.created_at DESC", user["id"]
        )
    return await _merge_task_state([_order_dto(r) for r in rows])


@app.delete("/api/orders/{order_id}")
async def delete_order(order_id: str, request: Request) -> dict:
    user = await _session_user(request)
    async with (await core_db.pool()).acquire() as con:
        row = await con.fetchrow(ORDER_COLUMNS + " WHERE o.id = $1", order_id)
    if row is None or row["user_id"] != user["id"]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    # Отменить можно только тот, что ещё не пошёл в работу: дальше файлы уже на диске.
    if row["status"] not in ("pending_approval", "rejected", "error"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Заказ уже одобрен админом — удалить может только админ."
        )
    async with (await core_db.pool()).acquire() as con:
        await con.execute("DELETE FROM orders WHERE id = $1", order_id)
    # Задачу в базе тяжёлых данных не удаляем, а помечаем отменённой: файлы и
    # историю чистит админ, воркер такие задачи пропускает.
    try:
        DATA.patch_order(order_id, {"status": "cancelled"})
    except Exception as exc:  # noqa: BLE001 — data может быть недоступна
        log.warning("отмена заказа %s: data не ответила (%s)", order_id, exc)
    return {"deleted": True}



# ------------------------------- Админка ------------------------------------ #
#
# Счётчики каталога, пользователей и заказов мозг считает сам из nnir_core;
# объём диска и очередь работ спрашивает у data (/internal/stats) — это его
# файлы и его воркеры.

async def _require_admin(request: Request) -> dict:
    """То же, что admin_user: чужому — 404, а не рассказ о правах."""
    return await admin_user(request)


@app.get("/api/admin/stats")
async def admin_stats(request: Request) -> dict:
    await _require_admin(request)
    async with (await core_db.pool()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT
              (SELECT COUNT(*) FROM users) AS users,
              (SELECT COUNT(*) FROM users WHERE is_admin) AS admins,
              (SELECT COUNT(*) FROM users WHERE banned) AS banned,
              (SELECT COUNT(*) FROM titles) AS titles,
              (SELECT COUNT(*) FROM orders) AS orders,
              (SELECT COUNT(*) FROM orders WHERE status IN ('queued','downloading')) AS active,
              (SELECT COUNT(*) FROM orders WHERE status = 'pending_approval') AS pending,
              (SELECT COUNT(*) FROM orders WHERE status = 'ready') AS ready,
              (SELECT COUNT(*) FROM orders WHERE status = 'error') AS errors,
              (SELECT COUNT(*) FROM orders WHERE status = 'rejected') AS rejected,
              (SELECT COALESCE(SUM(file_size),0) FROM orders WHERE status='ready') AS main_bytes,
              (SELECT COALESCE(SUM((f->>'size')::bigint),0) FROM orders, jsonb_array_elements(orders.files) f
                 WHERE orders.status='ready') AS files_bytes
            """
        )
    stats = {
        "users": row["users"],
        "admins": row["admins"],
        "banned": row["banned"],
        "titles": row["titles"],
        "orders": row["orders"],
        "active": row["active"],
        "pending": row["pending"],
        "ready": row["ready"],
        "errors": row["errors"],
        "rejected": row["rejected"],
        "mainBytes": int(row["main_bytes"] or 0),
        "filesBytes": int(row["files_bytes"] or 0),
        "bytes": 0,
        "jobsQueued": 0,
        "jobsRunning": 0,
        "jobsErrors": 0,
    }
    # Диск и очередь — забота data; если она недоступна, отдаём счётчики без них.
    try:
        extra = DATA.stats()
        stats["bytes"] = int(extra.get("bytes") or 0)
        stats["jobsQueued"] = int(extra.get("jobsQueued") or 0)
        stats["jobsRunning"] = int(extra.get("jobsRunning") or 0)
        stats["jobsErrors"] = int(extra.get("jobsErrors") or 0)
    except Exception as exc:  # noqa: BLE001
        log.warning("админка: data не отдала статистику (%s)", exc)
    return stats


@app.delete("/api/admin/orders/{order_id}")
async def admin_delete_order(order_id: str, request: Request) -> dict:
    """Удаление заказа: строка в nnir_core у мозга, файлы и задача — у data."""
    await _require_admin(request)
    async with (await core_db.pool()).acquire() as con:
        row = await con.fetchrow("SELECT id FROM orders WHERE id = $1", order_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заказ не найден.")
    await CAT.delete_order(order_id)
    try:
        await asyncio.to_thread(DATA.delete_task, order_id)
    except Exception as exc:  # noqa: BLE001 — data может быть недоступна
        log.warning("удаление задачи %s: data не ответила (%s)", order_id, exc)
    return {"deleted": True}


@app.get("/api/admin/orders")
async def admin_orders(request: Request) -> list[dict]:
    """Все заказы с именами владельцев — только чтение, файлы остаются у data."""
    await _require_admin(request)
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(ORDER_COLUMNS + " ORDER BY o.created_at DESC")
    return await _merge_task_state([_order_dto(r) for r in rows])


@app.get("/api/admin/users")
async def admin_users(
    request: Request, q: str = "", admins: str = "", ordered: str = ""
) -> dict:
    await _require_admin(request)
    q = q.strip()
    async with (await core_db.pool()).acquire() as con:
        rows = await con.fetch(
            """
            SELECT u.id, u.name, u.email, u.is_admin, u.banned, u.created_at,
                   (SELECT COUNT(*) FROM orders o WHERE o.user_id = u.id) AS orders,
                   (SELECT MAX(a.created_at) FROM activity a WHERE a.user_id = u.id) AS last_seen
            FROM users u
            WHERE ($1 = '' OR u.name ILIKE '%' || $1 || '%' OR u.email ILIKE '%' || $1 || '%')
              AND (NOT $2 OR u.is_admin)
              AND (NOT $3 OR EXISTS (SELECT 1 FROM orders o WHERE o.user_id = u.id))
            ORDER BY u.created_at DESC
            LIMIT 500
            """,
            q,
            admins == "1",
            ordered == "1",
        )
    users = []
    for r in rows:
        item = {
            "id": r["id"],
            "name": r["name"],
            "email": r["email"],
            "isAdmin": bool(r["is_admin"]),
            "banned": bool(r["banned"]),
            "createdAt": _iso(r["created_at"]),
            "orders": r["orders"],
        }
        if r["last_seen"] is not None:
            item["lastSeen"] = _iso(r["last_seen"])
        users.append(item)
    return {"users": users, "total": len(users)}


@app.patch("/api/admin/users/{user_id}")
async def admin_user_patch(user_id: str, request: Request) -> dict:
    me = await _require_admin(request)
    body = await _json_body(request, "isAdmin, banned")
    is_admin = body.get("isAdmin")
    banned = body.get("banned")
    if is_admin is None and banned is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Нечего менять: isAdmin или banned")
    if user_id == me["id"]:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Свой аккаунт менять нельзя: снимите права с другого админа."
        )
    sets, args = [], []
    if is_admin is not None:
        args.append(bool(is_admin))
        sets.append(f"is_admin = ${len(args)}")
    if banned is not None:
        args.append(bool(banned))
        sets.append(f"banned = ${len(args)}")
    args.append(user_id)
    async with (await core_db.pool()).acquire() as con:
        row = await con.fetchrow(
            f"UPDATE users SET {', '.join(sets)} WHERE id = ${len(args)}"
            " RETURNING id, name, email, avatar_color, is_admin, banned",
            *args,
        )
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Пользователь не найден")
        # Бан — ещё и выкидываем все сессии, чтобы человек не дожил до их конца.
        if banned:
            await con.execute("DELETE FROM sessions WHERE user_id = $1", user_id)
    return {"user": _user_dto(row)}



# ----------------------------- Статистика ----------------------------------- #
#
# Срезы пишет фоновая задача: раз в N минут считает COUNT(*) по core и
# добавляет объём/очередь из data. Из истории рисуются графики админки, а
# `export` отдаёт компактный JSON или markdown — его копируют в чат модели,
# чтобы та посмотрела тренды и предложила, что делать с каталогом и очередью.

_STATS_GAUGES = (
    "users", "admins", "banned", "titles", "orders", "active", "pending",
    "ready", "errors", "rejected", "favorites", "comments", "watch",
    "bytes", "jobsQueued", "jobsRunning", "jobsErrors",
    "newUsers", "newTitles", "newOrders",
)
_STATS_DELTAS = ("users", "titles", "orders", "ready", "favorites", "comments", "watch", "bytes")


async def _stats_tick() -> dict:
    """Один срез: счётчики core + объём и очередь из data, если она жива."""
    extra: dict[str, Any] = {}
    try:
        extra = await asyncio.to_thread(DATA.stats)
    except Exception as exc:  # noqa: BLE001 — срез важнее свежести диска
        log.warning("статистика: data не отдала объём и очередь (%s)", exc)
    point = await core_db.collect_snapshot(extra)
    await core_db.prune_stats(STATS_RETENTION_DAYS)
    return point


async def _stats_collector() -> None:
    await asyncio.sleep(5)  # не мешаем старту: сначала каталог и пул
    while True:
        try:
            await _stats_tick()
        except Exception as exc:  # noqa: BLE001 — база может быть недоступна
            log.warning("статистика: срез не записан (%s)", exc)
        await asyncio.sleep(STATS_INTERVAL_MIN * 60)


def _stats_digest(range_name: str, points: list[dict]) -> dict:
    """Срез для модели: текущие значения, изменение за период и сам ряд."""
    first, last = points[0], points[-1]
    current = {k: int(last.get(k) or 0) for k in _STATS_GAUGES}
    delta = {k: int(last.get(k) or 0) - int(first.get(k) or 0) for k in _STATS_DELTAS}
    return {
        "generatedAt": now_iso(),
        "range": range_name,
        "points": len(points),
        "from": first.get("t") or "",
        "to": last.get("t") or "",
        "units": {"bytes": "байты", "t": "UTC, ISO-8601"},
        "current": current,
        "delta": delta,
        "activity24h": last.get("activity") or {},
        "series": [
            {
                "t": p.get("t") or "",
                "users": p.get("users", 0),
                "titles": p.get("titles", 0),
                "orders": p.get("orders", 0),
                "ready": p.get("ready", 0),
                "active": p.get("active", 0),
                "pending": p.get("pending", 0),
                "errors": p.get("errors", 0),
                "bytes": p.get("bytes", 0),
                "newUsers": p.get("newUsers", 0),
                "newOrders": p.get("newOrders", 0),
                "jobsQueued": p.get("jobsQueued", 0),
            }
            for p in points
        ],
        "hint": (
            "Срез метрик сервиса NNIR: каталог, пользователи, заказы на скачивание, "
            "очередь ffmpeg и занятый диск. Нужен для выводов о трендах и узких местах; "
            "ряды уже агрегированы по корзинам, значения в current — на конец периода."
        ),
    }


def _stats_markdown(digest: dict) -> str:
    """Тот же срез таблицами — удобно вставить в чат модели без JSON."""
    current = digest["current"]
    delta = digest["delta"]
    labels = {
        "users": "Пользователи", "admins": "Админы", "banned": "Заблокированы",
        "titles": "Тайтлы", "orders": "Заказы", "active": "Качается",
        "pending": "Ждёт одобрения", "ready": "Готово", "errors": "Ошибки",
        "rejected": "Отклонено", "favorites": "Лайки", "comments": "Комментарии",
        "watch": "Прогресс просмотра", "bytes": "Занято, байт",
        "jobsQueued": "ffmpeg в очереди", "jobsRunning": "ffmpeg в работе",
        "jobsErrors": "ffmpeg ошибок", "newUsers": "Новых пользователей за 24 ч",
        "newTitles": "Новых тайтлов за 24 ч", "newOrders": "Новых заказов за 24 ч",
    }
    lines = [
        f"# NNIR — статистика за {digest['range']}",
        "",
        f"Снято: {digest['generatedAt']}; точек: {digest['points']}; "
        f"период: {digest['from']} → {digest['to']}.",
        "",
        "## Сейчас",
        "",
        "| Метрика | Значение |",
        "|---|---:|",
    ]
    for key in _STATS_GAUGES:
        lines.append(f"| {labels.get(key, key)} | {current[key]:,} |".replace(",", " "))
    lines += ["", "## Изменение за период", "", "| Метрика | Δ |", "|---|---:|"]
    for key in _STATS_DELTAS:
        change = delta[key]
        lines.append(f"| {labels.get(key, key)} | {change:+d} |")
    activity = digest.get("activity24h") or {}
    if activity:
        lines += ["", "## Активность за 24 ч", "", "| Событие | Кол-во |", "|---|---:|"]
        for kind, count in activity.items():
            lines.append(f"| {kind} | {count} |")
    lines += [
        "",
        "## Ряд",
        "",
        "| Время | users | titles | orders | ready | active | pending | errors | bytes |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p in digest["series"]:
        lines.append(
            f"| {p['t']} | {p['users']} | {p['titles']} | {p['orders']} | {p['ready']} "
            f"| {p['active']} | {p['pending']} | {p['errors']} | {p['bytes']} |"
        )
    lines += ["", f"_{digest['hint']}_", ""]
    return "\n".join(lines)


@app.get("/api/admin/stats/history")
async def admin_stats_history(
    request: Request, range: str = Query("24h", pattern="^(24h|7d|30d)$")
) -> dict:
    """История срезов для графиков админки (по одной точке на корзину)."""
    await admin_user(request)
    if not core_db.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "База мозга не подключена")
    name, bucket, points = await core_db.stats_history(range)
    return {"range": name, "bucket": bucket, "points": points}


@app.post("/api/admin/stats/snapshot")
async def admin_stats_snapshot(request: Request) -> dict:
    """Снять срез прямо сейчас — кнопка «Снять срез» в панели."""
    await admin_user(request)
    try:
        point = await _stats_tick()
    except Exception as exc:  # noqa: BLE001 — база/схема могут быть недоступны
        log.warning("статистика: ручной срез не записан (%s)", exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Не удалось снять срез")
    return {"snapshot": point}


@app.get("/api/admin/stats/export")
async def admin_stats_export(
    request: Request,
    range: str = Query("7d", pattern="^(24h|7d|30d)$"),
    format: str = Query("json", pattern="^(json|markdown)$"),
):
    """Выгрузка для модели: JSON или markdown. Если срезов ещё нет — снимаем."""
    await admin_user(request)
    if not core_db.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "База мозга не подключена")
    name, _bucket, points = await core_db.stats_history(range)
    if not points:
        try:
            points = [await _stats_tick()]
        except Exception as exc:  # noqa: BLE001
            log.warning("статистика: выгрузка без срезов (%s)", exc)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Срезов статистики ещё нет")
    digest = _stats_digest(name, points)
    if format == "markdown":
        return PlainTextResponse(_stats_markdown(digest), media_type="text/markdown; charset=utf-8")
    return digest


@app.post("/api/admin/cache/purge")
async def admin_cache_purge(request: Request) -> dict:
    """Сбросить кеши Redis: списки раздач и результаты поиска.

    Нужно, когда трекеры отдали мусор и он осел в кеше на 20 минут, или после
    смены правил поиска. Админский путь: чужим — 404, как и вся админка.
    """
    await admin_user(request)
    r = get_redis()
    if r is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Redis не настроен")
    deleted = {"torrents": 0, "search": 0}
    for name, pattern in (("torrents", "nnir:torrents:*"), ("search", "nnir:search:*")):
        try:
            async for key in r.scan_iter(match=pattern, count=200):
                deleted[name] += int(await r.delete(key) or 0)
        except Exception as exc:  # noqa: BLE001 — Redis мог упасть
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Redis не ответил: {exc}")
    return {"deleted": deleted}


# ----------------------- Внутренний API для data ---------------------------- #
# Сессии принадлежат мозгу; data спрашивает их отсюда, чтобы не держать
# собственное соединение с nnir_core ради проверки прав на стриминг.

def _data_ok(request: Request) -> bool:
    """Проверка общего секрета для /internal/* (data → мозг)."""
    expected = os.environ.get("NNIR_DATA_TOKEN", "")
    if not expected:
        return False
    got = request.headers.get("x-data-token", "")
    return hmac.compare_digest(got, expected)


@app.get("/internal/session")
async def internal_session(request: Request) -> dict:
    if not _data_ok(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нужен X-Data-Token")
    token = ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    token = token or (request.query_params.get("token") or "").strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Нет токена")
    user = await core_db.user_by_token(token)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Сессия не найдена")
    return {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "avatarColor": user["avatar_color"],
        "isAdmin": bool(user["is_admin"]),
        "banned": bool(user["banned"]),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
