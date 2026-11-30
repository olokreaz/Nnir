import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { Subscription, combineLatest } from 'rxjs';
import { CatalogService } from '../../services/catalog.service';
import { FavoritesService } from '../../services/favorites.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { TitleRowComponent } from '../../components/title-row/title-row';
import { MarqueeRowComponent } from '../../components/marquee-row/marquee-row';
import { GenreInfo, Title, splitGenres } from '../../models/title';

/** Сколько карточек видим в одной ленте; остальное — на странице жанра. */
const ROW_SIZE = 20;

/**
 * Главная — ленты как в видеосервисе:
 *   1. «Избранное» — бегущая лента (гостю/пустому избранному — выбор редакции);
 *   2. «Рекомендуем вам» — по жанрам избранного + рейтинг/лайки из БД;
 *   3. «Всякая всячина» — перемешанная подборка (порядок меняется раз в день);
 *   4. жанровые ленты из /api/genres, по 20 карточек, «Смотреть все» → /genre/<жанр>.
 * Источник — только БД через API; авто-обновление каждые 30 с и по фокусу вкладки.
 */
@Component({
  selector: 'app-catalog',
  imports: [TitleRowComponent, MarqueeRowComponent],
  templateUrl: './catalog.html',
})
export class CatalogComponent implements OnInit, OnDestroy {
  protected readonly loading = signal(true);
  protected readonly error = signal<string | null>(null);
  protected readonly newsFlash = signal(false);

  /** Верхняя бегущая лента: избранное (или выбор редакции, если пусто). */
  protected readonly favoriteRow = signal<{
    heading: string;
    hint: string;
    items: Title[];
    moreLink?: string | (string | number)[];
  } | null>(null);

  protected readonly recommended = signal<Title[]>([]);
  protected readonly recommendedHint = signal('По рейтингу и популярности в базе');
  protected readonly misc = signal<Title[]>([]);
  protected readonly genreRows = signal<{ genre: string; label: string; count: number; items: Title[] }[]>([]);
  protected readonly continueWatching = signal<Title[]>([]);

  private readonly catalog = inject(CatalogService);
  private readonly favorites = inject(FavoritesService);
  private readonly history = inject(WatchHistoryService);
  private readonly subs = new Subscription();

  ngOnInit(): void {
    this.subs.add(this.catalog.loading.subscribe((l) => this.loading.set(l)));
    this.subs.add(this.catalog.error.subscribe((e) => this.error.set(e)));
    this.subs.add(
      this.catalog.newIds.subscribe((ids) => {
        if (ids.length > 0) this.newsFlash.set(true);
      }),
    );

    // Каталог + избранное + жанры → все ленты главной.
    this.subs.add(
      combineLatest([this.catalog.titles, this.favorites.ids, this.catalog.genres]).subscribe(
        ([titles, ids, genres]) => {
          if (titles.length === 0) return;
          this.buildFavoriteRow(titles, ids);
          this.buildRecommended(titles, ids);
          this.misc.set(shuffled(titles).slice(0, ROW_SIZE));
          this.genreRows.set(buildGenreRows(titles, genres, ROW_SIZE));
        },
      ),
    );

    // «Продолжить просмотр» — история с сервера, сопоставленная с каталогом.
    this.subs.add(
      combineLatest([this.catalog.titles, this.history.progress]).subscribe(([titles, progress]) => {
        const watched = new Map(progress.map((p) => [p.titleId, p]));
        this.continueWatching.set(
          titles
            .filter((t) => watched.has(t.id))
            .sort((a, b) => +new Date(watched.get(b.id)!.updatedAt) - +new Date(watched.get(a.id)!.updatedAt)),
        );
      }),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }

  /** Первая лента: избранное пользователя, иначе — выбор редакции / топ рейтинга. */
  private buildFavoriteRow(titles: Title[], ids: string[]): void {
    const byId = new Map(titles.map((t) => [t.id, t]));
    const favorites = ids.map((id) => byId.get(id)).filter((t): t is Title => !!t);

    if (favorites.length > 0) {
      this.favoriteRow.set({
        heading: 'Избранное',
        hint: `Ваших тайтлов: ${favorites.length} · лента крутится, наведение её останавливает`,
        items: favorites,
        moreLink: '/favorites',
      });
      return;
    }

    const featured = titles.filter((t) => t.featured);
    const fallback = (featured.length > 0 ? featured : [...titles].sort((a, b) => b.rating - a.rating)).slice(0, 12);
    this.favoriteRow.set({
      heading: featured.length > 0 ? 'Выбор редакции' : 'Лучшее в каталоге',
      hint: 'Пока в избранном пусто — нажмите ♥ на карточке, и лента станет вашей',
      items: fallback,
    });
  }

  /** Вторая лента: рекомендации по жанрам избранного + рейтинг/лайки из БД. */
  private buildRecommended(titles: Title[], ids: string[]): void {
    const likedIds = new Set(ids);
    const liked = titles.filter((t) => likedIds.has(t.id));

    const genreWeight = new Map<string, number>();
    for (const t of liked) {
      for (const g of splitGenres(t.genre)) {
        const key = g.toLowerCase();
        genreWeight.set(key, (genreWeight.get(key) ?? 0) + 1);
      }
    }

    const scored = titles
      .filter((t) => !likedIds.has(t.id))
      .map((t) => {
        const overlap = splitGenres(t.genre).filter((g) => genreWeight.has(g.toLowerCase())).length;
        const score = overlap * 3 + t.rating / 2 + Math.min(t.likes, 20) * 0.3 + (t.featured ? 1 : 0);
        return { t, score };
      });
    scored.sort((a, b) => b.score - a.score || b.t.rating - a.t.rating);

    // Добираем рейтингом, если кандидатов меньше, чем помещается в ленту.
    const picked = scored.map((s) => s.t);
    const pickedIds = new Set(picked.map((t) => t.id));
    const fill = titles.filter((t) => !pickedIds.has(t.id) && !likedIds.has(t.id));

    this.recommended.set([...picked, ...fill].slice(0, ROW_SIZE));
    this.recommendedHint.set(
      genreWeight.size > 0 ? 'Подобрано по жанрам вашего избранного' : 'По рейтингу и популярности в базе',
    );
  }
}

/** Жанровые ленты: по жанру из БД — до N тайтлов, лучшие по рейтингу. */
function buildGenreRows(
  titles: Title[],
  genres: GenreInfo[],
  limit: number,
): { genre: string; label: string; count: number; items: Title[] }[] {
  const rows = genres
    .map(({ genre, count }) => {
      const key = genre.toLowerCase();
      const items = titles
        .filter((t) => splitGenres(t.genre).some((g) => g.toLowerCase() === key))
        .sort((a, b) => b.rating - a.rating || a.title.localeCompare(b.title, 'ru'))
        .slice(0, limit);
      return { genre, label: genre.charAt(0).toUpperCase() + genre.slice(1), count, items };
    })
    .filter((r) => r.items.length > 0);

  return rows.sort((a, b) => b.count - a.count || a.genre.localeCompare(b.genre, 'ru'));
}

/** Перемешивание, зависящее от даты: «всякая всячина» меняется раз в день. */
function shuffled(items: Title[]): Title[] {
  const arr = [...items];
  const rand = mulberry32(daySeed());
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(rand() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  return arr;
}

function daySeed(): number {
  const d = new Date();
  return d.getFullYear() * 10000 + (d.getMonth() + 1) * 100 + d.getDate();
}

/** Компактный PRNG (mulberry32) — детерминированное перемешивание без зависимостей. */
function mulberry32(seed: number): () => number {
  let a = seed;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
