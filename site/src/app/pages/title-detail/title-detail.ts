import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { HttpClient } from '@angular/common/http';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { Subscription, delay, of, switchMap, tap, timer } from 'rxjs';
import { distinctUntilChanged, map } from 'rxjs/operators';
import { CatalogService } from '../../services/catalog.service';
import { FavoritesService } from '../../services/favorites.service';
import { CommentsService } from '../../services/comments.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { AuthService } from '../../services/auth.service';
import { OrdersService, Order } from '../../services/orders.service';
import { TokenStore } from '../../services/token-store';
import { ActivityService } from '../../services/activity.service';
import { TitleCardComponent } from '../../components/title-card/title-card';
import { Comment } from '../../models/comment';
import { CATEGORY_LABELS, Title, TorrentResult } from '../../models/title';

@Component({
  selector: 'app-title-detail',
  imports: [RouterLink, TitleCardComponent, DatePipe],
  templateUrl: './title-detail.html',
})
export class TitleDetailComponent implements OnInit, OnDestroy {
  protected readonly title = signal<Title | null>(null);
  protected readonly loading = signal(true);
  protected readonly notFound = signal(false);
  /** Постер не загрузился (404/битый путь) — показываем заглушку вместо иконки битой картинки. */
  protected readonly posterFailed = signal(false);
  /** Кадры, которые не загрузились, — просто не показываем их плитки. */
  protected readonly failedStills = signal<Set<string>>(new Set());

  protected failStill(src: string): void {
    const next = new Set(this.failedStills());
    next.add(src);
    this.failedStills.set(next);
  }

  /** Лайк текущего пользователя. */
  protected readonly liked = signal(false);
  /** Счётчик лайков: из каталога +1, если лайкнул пользователь. */
  protected readonly likeCount = signal(0);

  /** Комментарии + текст формы. */
  protected readonly comments = signal<Comment[]>([]);
  protected readonly commentText = signal('');
  protected readonly commentName = signal('');
  protected readonly posting = signal(false);

  /** Похожие: та же категория/жанр, без текущего. */
  protected readonly similar = signal<Title[]>([]);

  protected readonly isGuest = signal(true);
  protected readonly isAdmin = signal(false);
  protected readonly userName = signal('');
  // Раздачи по торрент-трекерам («Где скачать»): null — ещё не грузили,
  // переключатель виден всегда, список подгружается при клике.
  protected readonly torrents = signal<TorrentResult[] | null>(null);
  protected readonly torrentsLoading = signal(false);
  /** Сезон-фильтр: null — все раздачи, иначе только с этим сезоном. */
  protected readonly selectedSeason = signal<number | null>(null);
  /** Все сезоны, которые встречались в раздачах (не пропадают при фильтре). */
  protected readonly seasons = signal<number[]>([]);
  /** Часть сезона (курс): «Season 1 Part 2» → P2. */
  protected readonly selectedPart = signal<number | null>(null);
  protected readonly parts = signal<number[]>([]);

  /**
   * Год тайтла, которого нет ни у одной раздачи (0 — всё в порядке).
   * У «Красотки» 1990 в списке бывают только ремейки/одноимённые фильмы —
   * об этом честнее сказать, чем молча подсунуть чужой год.
   */
  protected readonly yearGap = computed(() => {
    const t = this.title();
    const year = t?.year;
    const list = this.torrents();
    if (!year || !list || list.length === 0) return 0;
    // Год сверяем только у фильмов: у сериалов и аниме в тайтле год первого
    // сезона, и предупреждение «нет ни одной с 2021» было бы враньём —
    // у «Реинкорнации» раздачи честно помечены S01/S02/S03 с другими годами.
    if (t?.category !== 'classic' && t?.category !== 'rus') return 0;
    return list.some((r) => r.yearMatch) ? 0 : year;
  });
  /** Заказ «Где скачать → Заказать»: id созданного заказа / флаг процесса. */
  protected readonly ordering = signal(false);
  protected readonly myOrder = signal<Order | null>(null);
  // Выбор способа заказа: модалка «Скачать сейчас / В очередь на одобрение»
  // для обычного юзера (админ качает сразу, без подтверждения).
  protected readonly orderModal = signal(false);
  // «Заглянуть в торрент»: какие файлы он тянет (раскрытие по magnet).
  // Кеш в Map: magnet -> {files, error} — сворачивание/разворачивание не грузит заново.
  protected readonly peekOpen = signal('');                       // magnet, чей список открыт
  protected readonly peekLoading = signal(false);
  protected readonly peekStore = new Map<string, { files: { path: string; size: number }[] | null; error: string }>();

  private id = '';
  private readonly subs = new Subscription();
  /** Подписки текущего тайтла: сбрасываются при переходе на другой. */
  private titleSubs = new Subscription();

  private route = inject(ActivatedRoute);
  private router = inject(Router);
  private catalog = inject(CatalogService);
  private favorites = inject(FavoritesService);
  private commentsSvc = inject(CommentsService);
  private history = inject(WatchHistoryService);
  private auth = inject(AuthService);
  private http = inject(HttpClient);
  private ordersSvc = inject(OrdersService);
  private tokens = inject(TokenStore);
  private activity = inject(ActivityService);

  ngOnInit(): void {
    this.subs.add(
      this.auth.user.subscribe((u) => {
        this.isGuest.set(u === null);
        this.isAdmin.set(u?.isAdmin ?? false);
        this.userName.set(u?.name ?? '');
      }),
    );

    // Переход между тайтлами (например, клик по «Похожее») не пересоздаёт
    // компонент: Angular переиспользует его для того же маршрута. Следим за :id.
    this.subs.add(
      this.route.paramMap
        .pipe(
          map((p) => p.get('id')),
          distinctUntilChanged(),
        )
        .subscribe((id) => {
          if (!id) {
            this.notFound.set(true);
            this.loading.set(false);
            return;
          }
          this.reloadTitle(id);
        }),
    );
  }

  /** Данные тайтла: и первый заход, и переход с другого тайтла. */
  private reloadTitle(id: string): void {
    // Подписки прошлого тайтла больше не нужны, состояние сбрасываем.
    this.titleSubs.unsubscribe();
    this.titleSubs = new Subscription();
    this.id = id;
    this.loading.set(true);
    this.notFound.set(false);
    this.title.set(null);
    this.comments.set([]);
    this.similar.set([]);
    this.torrents.set(null);
    this.myOrder.set(null);

    // Тайтл из кеша + фоновое обновление, если каталог ещё не загружен.
    this.titleSubs.add(
      this.catalog.getById(id).subscribe({
        next: (t) => {
          if (t) {
            this.title.set(t);
            this.likeCount.set(t.likes);
          } else {
            this.notFound.set(true);
          }
          this.loading.set(false);
        },
        error: () => {
          this.notFound.set(true);
          this.loading.set(false);
        },
      }),
    );

    // Лайк-состояние.
    this.titleSubs.add(this.favorites.isFavorite(id).subscribe((v) => this.liked.set(v)));

    // Комментарии.
    this.titleSubs.add(this.commentsSvc.byTitle(id).subscribe((c) => this.comments.set(c)));

    // Существующий заказ на этот тайтл (у авторизованного): если есть — кнопка
    // «Заказать» блокируется, вместо неё показывается статус «в обработке».
    if (!this.isGuest()) {
      this.titleSubs.add(
        this.ordersSvc.list().subscribe((orders) => {
          const mine = orders.find((o) => o.titleId === id);
          if (mine) {
            this.myOrder.set(mine);
            this.ordersSvc.remember(mine);
          }
        }),
      );
    }

    // Похожие: сервер подбирает локально (каталог) + в фоне из OMDB.
    // Сразу зовём /similar — вернёт локальные мгновенно; повтор через 4с
    // подхватит внешние, которые сервер докешировал после открытия детальной.
    this.loadSimilar(id, 0);
    this.titleSubs.add(timer(4000).pipe(switchMap(() => this.http.get<Title[]>(`/api/titles/${id}/similar`))).subscribe((list) => {
      if (list.length) this.similar.set(list);
    }));

    // Локальный fallback: каталог без серверного ответа.
    this.titleSubs.add(
      this.catalog.getCatalog().subscribe((items) => {
        const current = items.find((t) => t.id === id);
        if (!current) return;
        const sameGenre = items.filter(
          (t) => t.id !== id && t.category === current.category && t.genre === current.genre,
        );
        const sameCat = items.filter(
          (t) => t.id !== id && t.category === current.category && t.genre !== current.genre,
        );
        const rest = items.filter((t) => t.id !== id && t.category !== current.category);
        // Не перезаписываем серверный ответ, если он уже пришёл.
        if (!this.similar().length) {
          this.similar.set([...sameGenre, ...sameCat, ...rest].slice(0, 5));
        }
      }),
    );

    // Отметить просмотр — тайтл попадёт в «Продолжить просмотр».
    this.titleSubs.add(this.history.touch(id, 12).subscribe());
  }

  /** Похожие от сервера (/api/titles/{id}/similar), без блокировки детальной.
   * Сервер подогревает внешние похожие фоном после открытия детальной
   * (~10с: поиск в OMDB + скачивание постеров) — переспрашиваем с паузой,
   * пока не увидим разницу или отдаём локальный вариант. */
  private loadSimilar(id: string, attempt: number): void {
    this.titleSubs.add(
      this.http.get<Title[]>(`/api/titles/${id}/similar`).pipe(
        tap((list) => {
          if (list.length) this.similar.set(list);
          // Внешние OMDB-похожие гонятся фоном: перепроверяем пару раз с паузой.
          if (attempt < 6 && list.length <= 12) {
            this.titleSubs.add(timer(2500 + attempt * 1800).pipe(
              switchMap(() => this.http.get<Title[]>(`/api/titles/${id}/similar`)),
            ).subscribe((again) => {
              if (again.length && JSON.stringify(again) !== JSON.stringify(list)) {
                this.similar.set(again);
              } else {
                this.loadSimilar(id, attempt + 1);
              }
            }));
          }
        }),
        switchMap(() => of<Title[]>([])),
      ).subscribe(),
    );
  }

  /** «Заказать»: поставить тайтл в очередь скачивания (автовыбор лучшей).
   * Админ качает сразу (без одобрения); обычный юзер сначала выбирает
   * способ — «скачать сейчас» или «в очередь на одобрение» (модалка). */
  order(): void {
    if (this.ordering() || this.myOrder() || !this.id) return;
    // Не-админ: сначала выбор способа (модалка). Админу — сразу автовыбор.
    if (!this.isAdmin()) {
      this.orderModal.set(true);
      return;
    }
    this.ordering.set(true);
    this.subs.add(
      this.ordersSvc.order(this.id).subscribe((o) => {
        this.ordering.set(false);
        if (o) {
          this.myOrder.set(o);
          this.ordersSvc.remember(o);
        }
      }),
    );
  }

  /** «Скачать сейчас» (модалка): автовыбор лучшей раздачи, сразу в очередь. */
  orderNow(): void {
    this.orderModal.set(false);
    this.ordering.set(true);
    this.subs.add(
      this.ordersSvc.order(this.id).subscribe((o) => {
        this.ordering.set(false);
        if (o) {
          this.myOrder.set(o);
          this.ordersSvc.remember(o);
        }
      }),
    );
  }

  /** «В очередь на одобрение» (модалка): конкретная раздача → ждёт админа. */
  orderQueued(): void {
    this.orderModal.set(false);
    // Берём лучшую по сидам из уже загруженного списка; если его нет —
    // подгружаем раздачи и заказываем после (выбор конкретной раздачи).
    const list = this.torrents();
    if (list && list.length) {
      const best = [...list].sort((a, b) => (b.seeds ?? 0) - (a.seeds ?? 0))[0];
      this.orderThis(best);
      return;
    }
    this.loadTorrents();
    this.subs.add(
      timer(500).pipe(switchMap(() => of(null))).subscribe(() => {
        const again = this.torrents();
        const best = again && again.length
          ? [...again].sort((a, b) => (b.seeds ?? 0) - (a.seeds ?? 0))[0]
          : null;
        if (best) this.orderThis(best);
      }),
    );
  }

  /** [Админ] Загрузить свой архив (.zip) прямо на тайтл — без торрента. */
  protected readonly uploading = signal(false);
  onUpload(e: Event): void {
    const input = e.target as HTMLInputElement;
    const file = input?.files?.[0] ?? null;
    this.upload(file);
    input.value = ''; // чтобы можно было выбрать тот же файл повторно
  }

  upload(file: File | null): void {
    if (!file || !this.id || this.uploading()) return;
    this.uploading.set(true);
    this.subs.add(
      this.ordersSvc.adminUpload(this.id, file).subscribe((o) => {
        this.uploading.set(false);
        if (o) {
          this.myOrder.set(o);
          this.ordersSvc.remember(o);
        }
      }),
    );
  }

  /** «Заказать эту раздачу»: пользователь выбрал конкретный magnet из списка.
   * Такой заказ всегда уходит на одобрение админа (не качается сам). */
  orderThis(r: TorrentResult): void {
    if (this.ordering() || this.myOrder() || !this.id || !r.magnet) return;
    this.ordering.set(true);
    this.subs.add(
      this.ordersSvc.order(this.id, 1, r.magnet).subscribe((o) => {
        this.ordering.set(false);
        if (o) {
          this.myOrder.set(o);
          this.ordersSvc.remember(o);
        }
      }),
    );
  }

  /** Открыть трейлер (поиск на YouTube по названию). */
  trailerUrl(): string {
    const q = encodeURIComponent(`${this.title()?.title ?? ''} трейлер`);
    return `https://www.youtube.com/results?search_query=${q}`;
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
    this.titleSubs.unsubscribe();
  }

  /** Загрузка раздач с трекеров («Где скачать») — по нажатию, без блокировки. */
  loadTorrents(): void {
    if (this.torrents() !== null || this.torrentsLoading()) return;
    this.fetchTorrents();
  }

  /** Выбрать сезон: список перезапрашивается с `&season=N`, null — все. */
  protected pickSeason(season: number | null): void {
    if (season === this.selectedSeason()) return;
    this.selectedSeason.set(season);
    this.selectedPart.set(null); // часть относится к прошлому сезону — сбрасываем
    this.reload();
  }

  /** Выбрать часть сезона (курс): «Season 1 Part 2» → &part=2. */
  protected pickPart(part: number | null): void {
    if (part === this.selectedPart()) return;
    this.selectedPart.set(part);
    this.reload();
  }

  /** Ручная раздача (админ): magnet-ссылка или .torrent-файл в очередь. */
  protected readonly manualMagnet = signal('');
  protected readonly manualMsg = signal('');
  protected readonly manualBusy = signal(false);
  /** Сразу качать (true) или положить в очередь на одобрение (false). */
  protected readonly manualStart = signal(true);

  protected toggleManualStart(e: Event): void {
    this.manualStart.set((e.target as HTMLInputElement).checked);
  }

  protected setManualMagnet(e: Event): void {
    this.manualMagnet.set((e.target as HTMLInputElement).value);
  }

  protected addManualMagnet(): void {
    const magnet = this.manualMagnet().trim();
    if (!/^magnet:\?xt=urn:btih:/i.test(magnet)) {
      this.manualMsg.set('Нужна ссылка вида magnet:?xt=urn:btih:…');
      return;
    }
    this.manualBusy.set(true);
    this.http
      .post<{ order: Order }>('/api/admin/orders/manual', {
        titleId: this.id,
        magnet,
        start: this.manualStart(),
      })
      .subscribe({
        next: (r) => {
          this.manualBusy.set(false);
          this.manualMagnet.set('');
          this.manualMsg.set('В очереди на одобрение: ' + (r.order?.id ?? 'ок'));
        },
        error: () => {
          this.manualBusy.set(false);
          this.manualMsg.set('Не принято: нужны права админа или ссылка битая');
        },
      });
  }

  protected uploadTorrent(e: Event): void {
    const input = e.target as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    this.manualBusy.set(true);
    this.http
      .post<{ order: Order }>('/api/admin/orders/torrent', file, {
        params: { title_id: this.id, start: this.manualStart() ? 1 : 0 },
        headers: { 'Content-Type': 'application/x-bittorrent' },
      })
      .subscribe({
        next: (r) => {
          this.manualBusy.set(false);
          this.manualMsg.set(`В очереди: ${r.order?.id ?? 'ок'} (${file.name})`);
        },
        error: () => {
          this.manualBusy.set(false);
          this.manualMsg.set('Файл не принят: нужны права админа или это не .torrent');
        },
      });
    input.value = '';
  }

  private reload(): void {
    this.torrents.set(null);
    this.torrentsLoading.set(false);
    this.fetchTorrents();
  }

  private fetchTorrents(): void {
    this.torrentsLoading.set(true);
    const season = this.selectedSeason();
    const part = this.selectedPart();
    const suffix =
      (season ? `&season=${season}` : '') + (part ? `&part=${part}` : '');
    this.subs.add(
      this.http
        .get<TorrentResult[]>(`/api/torrents?title_id=${encodeURIComponent(this.id)}${suffix}`)
        .subscribe({
          next: (list) => {
            this.torrents.set(list);
            this.torrentsLoading.set(false);
            const merged = new Set(this.seasons());
            const mergedParts = new Set(this.parts());
            for (const t of list) {
              for (const m of (t.seasonLabel ?? '').matchAll(/S(\d{1,2})/g)) {
                const n = Number(m[1]);
                if (n > 0) merged.add(n);
              }
              const p = t.part ?? Number((t.partLabel ?? '').match(/P(\d)/)?.[1] ?? 0);
              if (p > 0) mergedParts.add(p);
            }
            this.seasons.set([...merged].sort((a, b) => a - b));
            this.parts.set([...mergedParts].sort((a, b) => a - b));
          },
          error: () => {
            this.torrents.set([]);
            this.torrentsLoading.set(false);
          },
        }),
    );
  }

  /** Файлы (keш) для magnet — берутся из Map (сворачивание/разворачивание без сети). */
  protected peekOf(magnet: string): { files: { path: string; size: number }[] | null; error: string } {
    return this.peekStore.get(magnet) ?? { files: null, error: '' };
  }

  /** magnet-клик → событие в ленту «Недавние» (без блокировки перехода). */
  trackMagnet(r: TorrentResult): void {
    this.activity.log('magnet', this.id, (r.title || '').slice(0, 80)).subscribe();
  }

  /** «Заглянуть в торрент»: файлы внутри (POST /api/torrents/peek).
   * Кешируем по magnet (доп. кеш на сервере 24ч) — Swing back без сети. */
  peekTorrent(r: TorrentResult): void {
    const magnet = r.magnet || '';
    if (!magnet) return;
    if (this.peekOpen() === magnet && !this.peekLoading()) {   // повторный клик по открытому → сворачиваем
      this.peekOpen.set('');
      return;
    }
    this.peekOpen.set(magnet);
    const cached = this.peekStore.get(magnet);
    if (cached && cached.files !== null) return;               // уже грузили — просто раскрыли
    if (this.peekLoading()) return;
    this.peekLoading.set(true);
    this.subs.add(
      this.http.post<{ files: { path: string; size: number }[] }>(
        '/api/torrents/peek', { magnet },
      ).subscribe({
        next: (d) => {
          this.peekStore.set(magnet, { files: d.files ?? [], error: '' });
          this.peekLoading.set(false);
        },
        error: (e) => {
          this.peekStore.set(magnet, { files: [], error: e?.error?.detail ?? 'Не удалось получить содержимое торрента.' });
          this.peekLoading.set(false);
        },
      }),
    );
  }

  /** Серия, выбранная в предпросмотре на детальной (по умолчанию — первая). */
  protected readonly previewEp = signal(1);

  previewEpisode(e: Event): void {
    const v = (e.target as HTMLSelectElement | null)?.value;
    const n = v ? Number(v) : 1;
    this.previewEp.set(Number.isFinite(n) && n > 0 ? n : 1);
  }

  /** Метка выбранной серии (для кнопки «Смотреть E06»). */
  previewEpLabel(): string {
    const f = (this.myOrder()?.files ?? []).find((x) => x.episode === this.previewEp());
    return f?.label ?? `E${this.previewEp()}`;
  }

  /** URL превью-кадра готового заказа (?token=… — <img> не умеет Bearer). */
  previewUrl(o: Order): string | null {
    if (!o?.preview) return null;
    const t = this.tokens?.get?.() ?? null;
    return t ? `/api/stream/${o.id}/preview?token=${encodeURIComponent(t)}` : null;
  }

  /** Байты → читаемый размер (для файлов торрента). */
  fmtBytes(b: number): string {
    if (!b) return '';
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0, v = b;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${(i === 0 ? v : v.toFixed(1))} ${units[i]}`;
  }

  /** Человекочитаемый размер из байтов. */
  fmtSize(r: TorrentResult): string {
    if (r.size && r.size !== '') return this.cleanSize(r.size);
    const b = r.sizeBytes ?? 0;
    if (!b) return '';
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0;
    let v = b;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(1)} ${units[i]}`;
  }

  private cleanSize(size: string): string {
    // из трекеров приходят сущности вида «154.72 GB» — уже очищены на бэке,
    // но подстрахуемся от &nbsp;
    return size.replace(/\u00a0/g, ' ').replace(/&nbsp;/g, ' ');
  }

  toggleLike(): void {
    this.favorites.toggle(this.id).subscribe((nowLiked) => {
      this.liked.set(nowLiked);
      this.likeCount.set(Math.max(0, this.likeCount() + (nowLiked ? 1 : -1)));
    });
  }

  /** Добавить комментарий. На ПР3 автор возьмётся из JWT-токена. */
  addComment(event: Event, nameInput: HTMLInputElement, textInput: HTMLInputElement): void {
    event.preventDefault();
    const text = textInput.value.trim();
    const name = (nameInput.value.trim() || 'Гость');
    if (!text) return;
    this.posting.set(true);
    this.commentsSvc.add(this.id, text, name, '#ff4d8d').subscribe((c) => {
      this.comments.set([c, ...this.comments()]);
      this.posting.set(false);
      textInput.value = '';
    });
  }

  /** Старт просмотра: обновляем прогресс. */
  startWatching(): void {
    this.history.touch(this.id, 30).subscribe();
  }

  /** Клик по тегу → поиск по нему. */
  searchTag(tag: string): void {
    this.router.navigate(['/search'], { queryParams: { q: tag } });
  }

  /** Хлебные крошки: категория → название. */
  categoryLabel(): string {
    const t = this.title();
    return t ? CATEGORY_LABELS[t.category] : '';
  }
}
