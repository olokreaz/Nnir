"""Клиент OMDB (omdbapi.com) + маппинг тайтлов каталога на IMDb-запросы.

Ключ API лежит в ~/develop/git/student/omdb-api-key (9 байт, hex) — в рантайме
читается из переменной окружения NNIR_OMDB_KEY; в compose передаётся из файла
через env_file, в git ключ не попадает (омма-файл вне репозитория).

Правила маппинга:
  - зарубежные сериалы/аниме ищем по официальному английскому названию
    (Breaking Bad, Death Note, ...) — OMDB их знает;
  - советскую классику — по английскому прокатному названию (The Diamond Arm,
    Operation Y, Gentlemen of Fortune, Office Romance);
  - русские сериалы — по транслиту оригинального названия (Fizruk, Univer...);
  - чего в OMDB нет (Иван Васильевич, Ивановы-Ивановы, Кухня, Интерны) —
    оставляем прежние данные, обогащение их не трогает.

Формат: id каталога -> параметры запроса к OMDB. imdb_id точнее title+year,
title+year включаются, чтобы OMDB вернул полный объект (постер, рейтинги, сюжет).
"""

OMDB_API = "https://www.omdbapi.com/"

# id каталога -> {имя для поиска OMDB}
TITLE_MAP: dict[str, dict] = {
    # --- Советская классика (англ. прокатные названия) ---
    "brilliantovaya": {"title": "The Diamond Arm"},  # точный год ломает поиск — ищем без него
    "gentlemen": {"title": "Gentlemen of Fortune", "year": 1971},
    "sluzhebny": {"title": "Office Romance", "year": 1977},
    "operaciya-y": {"title": "Operation Y", "year": 1965},
    # Иван Васильевич в OMDB отсутствует — не маппим, остаётся каталоговый.

    # --- Аниме (англ. названия) ---
    "death-note": {"title": "Death Note", "year": 2006},
    "attack-on-titan": {"title": "Attack on Titan", "year": 2013},
    "steins-gate": {"title": "Steins;Gate", "year": 2011},
    "fma-brotherhood": {"title": "Fullmetal Alchemist: Brotherhood", "year": 2009},
    "demons": {"title": "Demon Slayer: Kimetsu no Yaiba", "year": 2019},

    # --- Зарубежные сериалы ---
    "breaking-bad": {"title": "Breaking Bad", "year": 2008},
    "game-of-thrones": {"title": "Game of Thrones", "year": 2011},
    "sherlock": {"title": "Sherlock", "year": 2010},
    "the-office": {"title": "The Office", "year": 2005},
    "billions": {"title": "Billions", "year": 2016},

    # --- Российские сериалы (транслит; некоторых нет в OMDB) ---
    "fizruk": {"title": "Fizruk", "year": 2014},
    "univer": {"title": "Univer", "year": 2008},
    # Кухня (2012), Интерны (2010), Ивановы-Ивановы (2017) — в OMDB нет полноценно.
}


def omdb_query(catalog_id: str) -> dict | None:
    """Параметры запроса к OMDB для тайтла каталога (None — маппинга нет)."""
    return TITLE_MAP.get(catalog_id)