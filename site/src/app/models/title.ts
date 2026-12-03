/** Модель тайтла каталога.
 * Поля likes/addedAt/cast/tags/awards/stills/aiSummary рассчитаны на ПР3:
 * бэкенд будет отдавать их из БД, а фронт уже умеет их показывать —
 * менять придётся только источник (URL). */
export interface Title {
  id: string;
  title: string;
  year: number;
  genre: string;
  rating: number;
  category: 'classic' | 'rus' | 'anime' | 'series';
  description: string;
  poster: string;
  /** Хронометраж фильма в минутах (сериалы — через seasons). */
  duration?: number;
  seasons?: number;
  /** Счётчик лайков; на ПР3 приходит с сервера. */
  likes: number;
  /** Дата добавления в каталог — основа «Новинок» и самостоятельного обновления. */
  addedAt: string; // ISO-дата
  /** Актёры для детальной страницы. */
  cast?: string[];
  /** Теги (жанровые метки), кликабельные на детальной. */
  tags?: string[];
  /** Номинации/награды: «премия — название — статус/год». */
  awards?: { award: string; category: string; status: 'win' | 'nom'; year: number }[];
  /** Кадры из тайтла (галерея на детальной). */
  stills?: string[];
  /** Короткий AI-обзор тайтла. На ПР3 его будет генерировать бэкенд. */
  aiSummary?: string;
  /** Флаг «выбор редакции». */
  featured?: boolean;
}

/** Результат поиска по торрент-трекерам («Где скачать»). */
export interface TorrentResult {
  tracker: string;
  trackerName: string;
  title: string;
  size: string;
  sizeBytes?: number;
  seeds: number;
  peers: number;
  date: string;
  magnet: string;
  url: string;
  /** Какие сезоны заявляет раздача (S01, S01-S05…) — для бейджа в списке. */
  seasonLabel?: string;
  /** Есть ли в раздаче выбранный сезон (для фильтра по сезону). */
  seasonMatch?: boolean;
  /** Часть сезона (курс): 0 — не указана; P1/P2 в имени раздачи. */
  part?: number;
  partLabel?: string;
  partMatch?: boolean;
  /** Озвучки, заявленные в имени раздачи (студии, «Дубляж»). */
  voice?: string[];
  voiceLabel?: string;
  /** Год из имени раздачи (0 — не указан) и совпал ли он с годом тайтла. */
  year?: number;
  yearMatch?: boolean;
}

export type Category = Title['category'];

/** Названия категорий для подписей секций. */
export const CATEGORY_LABELS: Record<Category, string> = {
  classic: 'Классика · старые фильмы',
  rus: 'Российские сериалы',
  anime: 'Аниме',
  series: 'Зарубежные сериалы',
};

export const CATEGORY_LIST: Category[] = ['classic', 'rus', 'anime', 'series'];

/** Виды сортировки на странице категории. */
export type SortKey = 'popular' | 'rating' | 'year' | 'title';

/** Жанр из БД + сколько в нём тайтлов (для лент «по жанрам»). */
export interface GenreInfo {
  genre: string;
  count: number;
}

/** Разбор строки жанра «драма, триллер» на отдельные жанры. */
export function splitGenres(raw: string | undefined | null): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of String(raw ?? '').split(/[,;/|]+/)) {
    const g = part.trim();
    if (!g) continue;
    const key = g.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(g);
  }
  return out;
}

export const SORT_LABELS: Record<SortKey, string> = {
  popular: 'По популярности',
  rating: 'По рейтингу',
  year: 'По году',
  title: 'По названию',
};
