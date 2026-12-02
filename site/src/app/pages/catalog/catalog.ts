import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { Subscription, combineLatest } from 'rxjs';
import { CatalogService } from '../../services/catalog.service';
import { FavoritesService } from '../../services/favorites.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { TitleRowComponent } from '../../components/title-row/title-row';
import { MarqueeRowComponent } from '../../components/marquee-row/marquee-row';
import { WatchRowComponent, WatchCard } from '../../components/watch-row/watch-row';
import { OrdersService, Order } from '../../services/orders.service';
import { GenreInfo, Title, splitGenres } from '../../models/title';
import { WatchProgress } from '../../models/comment';
import { TokenStore } from '../../services/token-store';

/** Сколько карточек видим в одной ленте; остальное — на странице жанра. */
const ROW_SIZE = 20;

/** «Новинки» — тайтлы, добавленные ночным наполнением за последние дни. */
const FRESH_DAYS = 4;

/**
 * Главная — ленты как в видеосервисе:
 *   1. «Новинки» — бегущая лента из тайтлов, добавленных ночным наполнением
 *      (если свежих нет — избранное, иначе выбор редакции);
 *   2. «Продолжить просмотр» — скачано и реально начато (позиция из плеера);
 *   3. «Смотреть прямо сейчас» — готовые загрузки, которые ещё не начинали;
 *   4. «Избранное», «Рекомендуем вам», «Всякая всячина»;
 *   5. жанровые ленты из /api/genres, по 20 карточек, «Смотреть все» → /genre/<жанр>.
 * Источник — только БД через API; авто-обновление каждые 30 с и по фокусу вкладки.
 */
@Component({
  selector: 'app-catalog',
  imports: [TitleRowComponent, MarqueeRowComponent, WatchRowComponent],
  templateUrl: './catalog.html',
})
export class CatalogComponent implements OnInit, OnDestroy {
  protected readonly loading = signal(true);
  protected readonly error = signal<string | null>(null);
  protected readonly newsFlash = signal(false);

  /** Верхняя бегущая лента: новинки ночного наполнения (иначе — избранное). */
  protected readonly topRow = signal<{
    heading: string;
    hint: string;
    items: Title[];
    moreLink?: string | (string | number)[];
  } | null>(null);

  protected readonly recommended = signal<Title[]>([]);
  protected readonly recommendedHint = signal('По рейтингу и популярности в базе');
  protected readonly misc = signal<Title[]>([]);
  protected readonly genreRows = signal<{ genre: string; label: string; count: number; items: Title[] }[]>([]);
  /** Отдельная лента «Избранное» (даже если сверху крутятся «Новинки»). */
  protected readonly favoritesRow = signal<Title[]>([]);
  /** «Продолжить просмотр» — только скачанное, с реальной позицией в плеере. */
  protected readonly continueCards = signal<WatchCard[]>([]);
  /** «Смотреть сейчас» — готовые заказы без начатого просмотра. */
  protected readonly readyCards = signal<WatchCard[]>([]);

  private readonly catalog = inject(CatalogService);
  private readonly favorites = inject(FavoritesService);
  private readonly history = inject(WatchHistoryService);
  private readonly ordersSvc = inject(OrdersService);
  private readonly tokens = inject(TokenStore);
  private lastOrders: Order[] = [];
  private lastTitles: Title[] = [];
  private lastProgress: WatchProgress[] = [];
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
          this.buildTopRow(titles, ids);
          this.buildFavoritesRow(titles, ids);
          this.buildRecommended(titles, ids);
          this.misc.set(shuffled(titles).slice(0, ROW_SIZE));
          this.genreRows.set(buildGenreRows(titles, genres, ROW_SIZE));
        },
      ),
    );

    // «Продолжить просмотр» и «Смотреть сейчас» — только по заказам, которые
    // реально готовы к показу: история «открыл страницу тайтла» сюда не годится.
    this.subs.add(
      this.ordersSvc.list().subscribe((orders) => {
        this.buildWatchRows(orders);
      }),
    );
    this.subs.add(
      combineLatest([this.catalog.titles, this.history.progress]).subscribe(([titles, progress]) => {
        this.buildWatchRows(this.lastOrders, titles, progress);
      }),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }

  /** Верхняя лента: новинки ночного наполнения, иначе избранное, иначе редакция. */
  private buildTopRow(titles: Title[], ids: string[]): void {
    const fresh = freshTitles(titles);
    if (fresh.length > 0) {
      // Новинки + выбор редакции: лента не должна состоять из одного ночного
      // импорта, но свежее должно быть видно первым.
      const featured = titles.filter((t) => t.featured);
      const seen = new Set<string>();
      const items = [...fresh, ...featured].filter((t) => !seen.has(t.id) && seen.add(t.id)).slice(0, 12);
      this.topRow.set({
        heading: 'Новинки',
        hint: `Свежее из ночного наполнения за ${FRESH_DAYS} дн. и выбор редакции`,
        items,
      });
      return;
    }

    const byId = new Map(titles.map((t) => [t.id, t]));
    const favorites = ids.map((id) => byId.get(id)).filter((t): t is Title => !!t);
    if (favorites.length > 0) {
      this.topRow.set({
        heading: 'Избранное',
        hint: `Ваших тайтлов: ${favorites.length} · лента крутится, наведение её останавливает`,
        items: favorites,
        moreLink: '/favorites',
      });
      return;
    }

    const featured = titles.filter((t) => t.featured);
    const fallback = (featured.length > 0 ? featured : [...titles].sort((a, b) => b.rating - a.rating)).slice(0, 12);
    this.topRow.set({
      heading: featured.length > 0 ? 'Выбор редакции' : 'Лучшее в каталоге',
      hint: 'Пока в избранном пусто — нажмите ♥ на карточке, и лента станет вашей',
      items: fallback,
    });
  }

  /** «Избранное» отдельной лентой — даже когда сверху крутятся новинки. */
  private buildFavoritesRow(titles: Title[], ids: string[]): void {
    const byId = new Map(titles.map((t) => [t.id, t]));
    this.favoritesRow.set(ids.map((id) => byId.get(id)).filter((t): t is Title => !!t));
  }

  /**
   * Ленты «прямо в плеер». Берём только готовые заказы: «просмотрено» — это
   * реальная позиция в скачанном файле, а не открытая когда-то страница тайтла.
   */
  private buildWatchRows(
    orders: Order[],
    titles: Title[] = this.lastTitles,
    progress: WatchProgress[] = this.lastProgress,
  ): void {
    this.lastOrders = orders;
    this.lastTitles = titles;
    this.lastProgress = progress;
    const byId = new Map(titles.map((t) => [t.id, t]));
    const progressById = new Map(progress.map((p) => [p.titleId, p]));

    const cont: { card: WatchCard; ts: number }[] = [];
    const ready: WatchCard[] = [];

    for (const o of orders) {
      if (o.status !== 'ready') continue;
      const t = byId.get(o.titleId);
      // Старые заказы ссылаются на id, которых в каталоге уже нет (миграция из
      // SQLite): название и кадр берём из самого заказа, иначе лента пустая.
      const title = t?.title || o.title || o.titleId;
      if (!title) continue;
      const p = progressById.get(o.titleId);
      // У однофайлового заказа «номер серии» из имени файла (60fps → 60) —
      // в плеере это всё равно первый файл, поэтому серия 1.
      const single = (o.files?.length ?? 0) <= 1;
      const fileEp = single ? 1 : (o.files?.[0]?.episode ?? o.episode ?? 1);
      const ep = p?.episode || fileEp;
      // Досмотрено (последние 5 секунд) или даже не начинали — это не «продолжить».
      const started = !!p && p.position > 5 && (p.duration === 0 || p.position < p.duration - 5);
      if (started) {
        cont.push({
          ts: +new Date(p!.updatedAt),
          card: {
            orderId: o.id,
            titleId: o.titleId,
            title,
            poster: t?.poster || this.orderPoster(o),
            episode: ep,
            pct: p!.duration > 0 ? Math.round((p!.position / p!.duration) * 100) : (p!.progress ?? 0),
            label: `E${String(ep).padStart(2, '0')} · ${fmtPos(p!.position)}`,
          },
        });
      } else {
        const count = o.files?.length ?? 0;
        ready.push({
          orderId: o.id,
          titleId: o.titleId,
          title,
          poster: t?.poster || this.orderPoster(o),
          episode: fileEp,
          pct: 0,
          label: count > 1 ? `${count} серий · скачано` : 'скачано · можно смотреть',
        });
      }
    }

    cont.sort((a, b) => b.ts - a.ts);
    this.continueCards.set(cont.slice(0, ROW_SIZE).map((c) => c.card));
    this.readyCards.set(ready.slice(0, ROW_SIZE));
  }

  /** Кадр заказа, если тайтла нет в каталоге (старые id): <img> без токена не пустят. */
  private orderPoster(o: Order): string {
    if (!o.preview) return '';
    const t = this.tokens.get();
    return t ? `/api/stream/${o.id}/preview?token=${encodeURIComponent(t)}` : `/api/stream/${o.id}/preview`;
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

/** Тайтлы, добавленные ночным наполнением за последние FRESH_DAYS дней. */
function freshTitles(titles: Title[]): Title[] {
  const since = Date.now() - FRESH_DAYS * 86400_000;
  return titles
    .filter((t) => !!t.addedAt && +new Date(t.addedAt) >= since)
    .sort((a, b) => +new Date(b.addedAt) - +new Date(a.addedAt))
    .slice(0, 12);
}

/** Секунды → «12:34» / «1:02:03» для подписи «продолжить с…». */
function fmtPos(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return '0:00';
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
  return h
    ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
    : `${m}:${String(s).padStart(2, '0')}`;
}
