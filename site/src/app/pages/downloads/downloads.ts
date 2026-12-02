import { Component, CUSTOM_ELEMENTS_SCHEMA, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink, ActivatedRoute } from '@angular/router';
import { Subscription, interval, fromEvent, switchMap } from 'rxjs';
import { HttpClient } from '@angular/common/http';
import { OrdersService, Order } from '../../services/orders.service';
import { ActivityService, ActivityEvent } from '../../services/activity.service';
import { apiErrors } from '../../services/auth.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { TokenStore } from '../../services/token-store';
import { isBrowserRuntime } from '../../services/browser-globals';
import { VideoPlayerComponent } from '../../components/video-player/video-player';

/** Глава видеофайла (из mkv/mp4 через ffprobe — как секции на YouTube). */
export interface Chapter { title: string; start: number; end: number; dur: number }

/**
 * «Недавние»: лента последних взаимодействий (посмотрел, заказал, в избранное,
 * скачал magnet) + статусы загрузок. Опрос заказов каждые 3 с, пока есть
 * активные (queued/downloading). Готовые открываются в плеере (VidStack).
 */
@Component({
  selector: 'app-downloads',
  imports: [DatePipe, RouterLink, VideoPlayerComponent],
  templateUrl: './downloads.html',
  schemas: [CUSTOM_ELEMENTS_SCHEMA], // <media-player> и пр. из VidStack
})
export class DownloadsComponent implements OnInit, OnDestroy {
  protected readonly orders = signal<Order[]>([]);
  protected readonly events = signal<ActivityEvent[]>([]);
  protected readonly loading = signal(true);
  protected readonly playing = signal<Order | null>(null); // открытый в плеере заказ
  protected readonly videoUrl = signal<string | null>(null); // ObjectURL (блоб с токеном)
  protected readonly videoError = signal('');
  protected readonly hasActive = signal(false);
  protected readonly resumePos = signal(0);
  // Показывать оверлей «Продолжить с позиции?» перед стартом (как на Кинопоиске).
  protected readonly resumePrompt = signal<number | null>(null);
  // Текущая серия (для сериалов). null = первая. Селектор в плеере.
  protected readonly curEp = signal<number>(0);
  // Главы видеофайла (Intro/OP/Part A… — как секции на YouTube).
  protected readonly chapters = signal<Chapter[]>([]);
  // WebVTT с теми же главами — уходит в плеер треком kind="chapters".
  protected readonly chaptersSrc = signal('');

  private readonly ordersSvc = inject(OrdersService);
  private readonly activitySvc = inject(ActivityService);
  private readonly http = inject(HttpClient);
  private readonly watch = inject(WatchHistoryService);
  private readonly route = inject(ActivatedRoute);
  private readonly tokens = inject(TokenStore);
  private readonly subs = new Subscription();
  private lastSaved = 0; // защита от частых записей при движении ползунка
  private playAfterLoad: string | null = null; // автозапуск по ?play=<orderId>
  private playAfterEpisode: number | null = null; // и ?ep=<N> — нужная серия
  private resumeVideoUrl = ''; // отложенный src, когда показываем оверлей продолжения

  ngOnInit(): void {
    // При SSR document нет: подписки на события окна/документа — только в браузере.
    if (isBrowserRuntime) {
      // Esc закрывает плеер (как в кинотеатре).
      this.subs.add(
        fromEvent<KeyboardEvent>(document, 'keydown').subscribe((e) => {
          if (e.key === 'Escape' && this.playing()) this.closePlayer();
        }),
      );
      // Обновление страницы/уход — сохранить позицию, не дожидаясь 5-сек таймера.
      this.subs.add(
        fromEvent(document, 'pagehide').subscribe(() => this.savePosNow()),
      );
    }
    // «▶ Смотреть» со страницы тайтла ведёт сюда с ?play=<id>&ep=<N> — открыть сразу.
    this.subs.add(
      this.route.queryParamMap.subscribe((q) => {
        this.playAfterLoad = q.get('play');
        // Нужная серия для автозапуска (?ep=N с детальной).
        const epRaw = q.get('ep');
        const epN = epRaw ? Number(epRaw) : NaN;
        this.playAfterEpisode = Number.isFinite(epN) && epN > 0 ? epN : null;
        if (this.playAfterLoad && this.orders().length) this.tryAutoPlay();
      }),
    );
    // Лента «Недавние»: события с сервера + реактивное обновление.
    this.activitySvc.load();
    this.subs.add(this.activitySvc.events.subscribe((ev) => this.events.set(ev)));
    this.refresh();
    // пока есть активные — поллим
    this.subs.add(
      interval(3000)
        .pipe(switchMap(() => (this.hasActive() ? this.refresh$() : [])))
        .subscribe(),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
    if (this.videoUrl()) URL.revokeObjectURL(this.videoUrl()!);
  }

  private refresh$() {
    return this.ordersSvc.list();
  }

  refresh(): void {
    this.subs.add(
      this.ordersSvc.list().pipe(apiErrors()).subscribe({
        next: (list) => {
          this.orders.set(list);
          this.hasActive.set(list.some((o) => o.status === 'queued' || o.status === 'downloading'));
          this.loading.set(false);
          list.forEach((o) => this.ordersSvc.remember(o));
          if (this.playAfterLoad) this.tryAutoPlay();
        },
        error: () => (this.loading.set(false)),
      }),
    );
  }

  cancel(o: Order): void {
    if (!confirm(`Удалить заказ «${o.title || o.titleId}» и скачанные файлы?`)) return;
    this.subs.add(this.ordersSvc.cancel(o.id).subscribe(() => this.refresh()));
  }

  /** Открыть заказ в плеере: <video src> с ?token=… — браузер сам делает
   *  Range-запросы, файл не грузится целиком в память (блоб не годится для ГБ).
   *  Если уже смотрели (сохранённая позиция/серия) — показываем Кинопоиск-оверлей
   *  «Продолжить с позиции?» и ждём выбора до старта воспроизведения. */
  play(o: Order | null): void {
    if (!o || o.status !== 'ready') return;
    this.videoError.set('');
    this.playing.set(o);
    // Если пришли со страницы тайтла с ?ep=N — открыть сразу эту серию.
    const forcedEp = this.playAfterEpisode;
    this.playAfterEpisode = null;
    const saved = this.watch.snapshot().find((w) => w.titleId === o.titleId);
    // В заказах нумерация начинается с 1; используем реальный номер первого
    // файла, чтобы карточка серии сразу совпадала с открытым видео.
    const initialEp = forcedEp ?? saved?.episode ?? o.files?.[0]?.episode ?? 0;
    this.curEp.set(initialEp);
    this.resumePos.set(saved?.position ?? 0);
    this.resumePrompt.set(null);
    const url = this.sourceFor(o, initialEp);
    // Позиция «смотрено» есть и не в самом конце (последние 5с = досмотрен) —
    // предложить продолжить, иначе сразу играть с начала.
    if (forcedEp === null && this.resumePos() > 3 && saved!.duration && this.resumePos() < saved!.duration - 5) {
      this.resumePrompt.set(this.resumePos());
      this.resumeVideoUrl = url;
    } else {
      this.videoUrl.set(url);
      this.applyPrefsDelayed();
    }
    this.loadChapters(o, this.curEp());
  }

  /** Применить сохранённые громкость/скорость после подключения плеера. */
  private applyPrefsDelayed(): void {
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const p = document.querySelector('media-player');
        if (!p) return;
        const vol = Number(localStorage.getItem('nnir:volume'));
        if (Number.isFinite(vol) && vol >= 0 && vol <= 1) p.volume = vol;
        const rate = Number(localStorage.getItem('nnir:rate'));
        if (Number.isFinite(rate) && rate > 0 && rate <= 3) p.playbackRate = rate;
        // Понятная ошибка вместо пустого экрана: чаще всего это звук AC-3/DTS,
        // который браузер не декодирует. Бэкенд в этот момент уже собирает
        // AAC-копию и сам подменит файл в /api/stream.
        p.addEventListener(
          'error',
          () => {
            const code = (p as unknown as { error?: { code?: number } }).error?.code;
            if (code === 4 || code === 3) {
              this.videoError.set(
                'Браузер не смог воспроизвести файл — скорее всего, звук AC-3/DTS. ' +
                'Сервер уже готовит совместимую копию: попробуйте открыть видео через пару минут.',
              );
            }
          },
          { once: true },
        );
      });
    });
  }

  /**
   * HLS-плейлист серии, если data его собрала (несовместимый кодек: HEVC и т.п.).
   * Токен кладём в query — data протащит его в ссылки на сегменты.
   */
  private hlsFor(o: Order, ep: number): string | null {
    const path = o.mediaInfo?.episodes?.[String(ep)]?.hls;
    if (!path) return null;
    const t = this.tokens?.get?.() ?? null;
    return t ? `${path}?token=${encodeURIComponent(t)}` : path;
  }

  /** Что отдавать плееру: HLS, если он готов, иначе прогрессивный файл. */
  private sourceFor(o: Order, ep: number): string {
    return this.hlsFor(o, ep) ?? this.streamFor(o, ep);
  }

  /** URL текущей серии заказа (0 => первая; сервер вернёт filePath по умолчанию). */
  private streamFor(o: Order, ep: number): string {
    // streamUrl() добавляет ?token= только для localStorage-сессии. С
    // HttpOnly-cookie токена в URL нет, поэтому разделитель выбираем по факту.
    const base = this.ordersSvc.streamUrl(o.id);
    return `${base}${base.includes('?') ? '&' : '?'}episode=${ep}`;
  }

  /** Начать с начала (кнопка в оверлее). */
  startOver(): void {
    this.resumePrompt.set(null);
    this.resumePos.set(0);
    this.videoUrl.set(this.resumeVideoUrl || this.sourceFor(this.playing()!, this.curEp()));
  }

  /** Продолжить с сохранённой позиции (кнопка в оверлее). */
  resumePlay(): void {
    const pos = this.resumePrompt();
    this.resumePrompt.set(null);
    this.videoUrl.set(this.resumeVideoUrl || this.sourceFor(this.playing()!, this.curEp()));
    this.resumePos.set(pos ?? 0);
  }

  /** Текущее время из VidStack (событие time-update: detail = секунды). */
  private vidTime(e: Event): number {
    const d = (e as CustomEvent).detail;
    if (typeof d === 'number') return d;
    const p = (e.target as HTMLElement | null) as { currentTime?: number } | null;
    return p?.currentTime ?? 0;
  }

  /** Переключить серию в плеере (клик по кнопке в grid-списке серий). */
  onEpisodeChange(e: Event): void {
    const target = e.target as HTMLSelectElement | null;
    const ep = target ? Number(target.value) : 0;
    this.selectEpisode(Number.isFinite(ep) ? ep : 0);
  }

  selectEpisode(ep: number): void {
    if (!this.playing()) return;
    // Сохраняем позицию текущей серии перед уходом на другую.
    const p = document.querySelector('media-player') as ({ currentTime?: number; duration?: number } | null);
    if (p && this.playing()) {
      this.watch.savePosition(this.playing()!.titleId, this.curEp(), Math.floor(p.currentTime ?? 0), Math.floor(p.duration ?? 0));
    }
    this.curEp.set(ep);
    this.resumePos.set(0);
    this.resumePrompt.set(null);
    this.videoUrl.set(this.sourceFor(this.playing()!, ep));
    this.applyPrefsDelayed();
    this.loadChapters(this.playing()!, ep);
  }

  /** Главы текущей серии — GET /api/stream/{id}/chapters?episode=N. */
  loadChapters(o: Order, ep: number): void {
    this.chapters.set([]);
    // Трек снимаем сразу: иначе на новой серии останутся секции прошлой.
    this.chaptersSrc.set('');
    const t = this.tokens?.get?.() ?? null;
    const q = t ? `?episode=${ep}&token=${encodeURIComponent(t)}` : `?episode=${ep}`;
    this.http.get<Chapter[]>(`/api/stream/${o.id}/chapters${q}`)
      .pipe(apiErrors())
      .subscribe({
        next: (ch) => {
          const list = Array.isArray(ch) ? ch : [];
          this.chapters.set(list);
          // Трек — только когда глав реально несколько: одна глава занимает всю
          // полосу и ничего не даёт, а пустой трек лишний раз грузит сервер.
          if (list.length > 1) this.chaptersSrc.set(`/api/stream/${o.id}/chapters.vtt${q}`);
        },
        error: () => this.chapters.set([]),
      });
  }

  /** Перейти к главе (клик по секции — как на YouTube). */
  seekChapter(start: number): void {
    const p = document.querySelector('media-player') as ({ currentTime?: number } | null);
    if (p) p.currentTime = start;
  }

  /** Громкость → localStorage (переживает перезагрузку). */
  onVolume(e: Event): void {
    const d = (e as CustomEvent).detail;
    const v = typeof d === 'number' ? d : (d as { volume?: number } | null)?.volume;
    if (typeof v === 'number') localStorage.setItem('nnir:volume', String(v));
  }

  /** Скорость → localStorage. */
  onRate(e: Event): void {
    const d = (e as CustomEvent).detail;
    const r = typeof d === 'number' ? d : (d as { playbackRate?: number } | null)?.playbackRate;
    if (typeof r === 'number') localStorage.setItem('nnir:rate', String(r));
  }

  /** Секунды → «MM:SS» / «H:MM:SS» (метки глав). */
  fmtSec(sec: number): string {
    if (!Number.isFinite(sec) || sec < 0) return '0:00';
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
  }

  /** Метка текущей серии (для заголовка grid-списка в плеере). */
  curEpLabel(): string {
    if (this.curEp() === 0) return 'первая';
    const f = (this.playing()?.files ?? []).find((x) => x.episode === this.curEp());
    return f?.label ?? `E${String(this.curEp()).padStart(2, '0')}`;
  }

  /** Серии из files (для grid), или [] — у фильма одна. */
  episodes(o: Order | null): { label: string; episode: number }[] {
    if (!o || !o.files || o.files.length <= 1) return [];
    return o.files.map((f) => ({ label: f.label || `E${f.episode}`, episode: f.episode || 0 }));
  }

  /** «Продолжить с MM:SS» — человекочитаемый вид для кнопки. */
  fmtResume(sec: number): string {
    if (!sec || sec <= 0) return '';
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    const mmss = `${m}:${String(s).padStart(2, '0')}`;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : mmss;
  }

  /** Автозапуск по ?play=<id> (переход со страницы тайтла). */
  private tryAutoPlay(): void {
    if (!this.playAfterLoad) return;
    const o = this.orders().find((x) => x.id === this.playAfterLoad);
    if (o && o.status === 'ready' && !this.playing()) {
      this.playAfterLoad = null; // один раз
      this.play(o);
    }
  }

  /** Сохранить момент просмотра (раз в ~5с при воспроизведении). */
  onTime(e: Event): void {
    if (!this.playing()) return;
    const now = Date.now();
    if (now - this.lastSaved < 5000) return;
    this.lastSaved = now;
    const o = this.playing()!;
    const t = this.vidTime(e);
    const d = (document.querySelector('media-player') as { duration?: number } | null)?.duration ?? 0;
    this.watch.savePosition(o.titleId, this.curEp(), Math.floor(t), Math.floor(d));
  }

  /** Серых-спасение при закрытии: фиксируем финальную позицию. */
  onPause(e: Event): void {
    if (!this.playing()) return;
    const o = this.playing()!;
    const t = this.vidTime(e);
    const d = (document.querySelector('media-player') as { duration?: number } | null)?.duration ?? 0;
    this.watch.savePosition(o.titleId, this.curEp(), Math.floor(t), Math.floor(d));
  }

  /** Применить сохранённую позицию, если выбрали «Продолжить». */
  onMeta(e: Event): void {
    const d = (e as CustomEvent).detail;
    const duration = typeof d === 'number' ? d : (d as { duration?: number } | null)?.duration ?? 0;
    const p = document.querySelector('media-player') as { currentTime?: number } | null;
    if (p && this.resumePos() > 2 && duration) {
      p.currentTime = Math.min(this.resumePos(), duration - 1);
    }
  }

  closePlayer(): void {
    this.savePosNow();
    if (this.videoUrl()) URL.revokeObjectURL(this.videoUrl()!);
    this.videoUrl.set(null);
    this.playing.set(null);
    this.resumePrompt.set(null);
    this.resumePos.set(0);
    this.curEp.set(0);
    this.resumeVideoUrl = '';
    this.chapters.set([]);
    this.chaptersSrc.set('');
  }

  /** Мгновенно сохранить текущую позицию (закрытие, уход со страницы). */
  private savePosNow(): void {
    if (!this.playing() || !this.videoUrl()) return;
    const p = document.querySelector('media-player') as ({ currentTime?: number; duration?: number } | null);
    if (!p) return;
    this.watch.savePosition(
      this.playing()!.titleId, this.curEp(),
      Math.floor(p.currentTime ?? 0), Math.floor(p.duration ?? 0),
    );
  }

  /** Процент готовности для статуса downloading. */
  pct(o: Order): number {
    return Math.round((o.progress ?? 0) * 100);
  }

  /** URL кадра конкретной серии для фонового кадра и карточки-миниатюры. */
  episodePreviewUrl(o: Order, ep: number): string {
    const t = this.tokens.get();
    const query = new URLSearchParams({ episode: String(ep) });
    if (t) query.set('token', t);
    return `/api/stream/${encodeURIComponent(o.id)}/episode-preview?${query.toString()}`;
  }

  /** URL превью-кадра заказа (тоже ?token=… — <img> не умеет Bearer-заголовок). */
  previewUrl(o: Order): string {
    const t = this.tokens?.get?.() ?? null;
    return t ? `/api/stream/${o.id}/preview?token=${encodeURIComponent(t)}` : `/api/stream/${o.id}/preview`;
  }

  fmtSize(o: Order): string {
    const b = o.fileSize ?? 0;
    if (!b) return '';
    const u = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0, v = b;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(1)} ${u[i]}`;
  }

  statusLabel(o: Order): string {
    switch (o.status) {
      case 'queued': return 'В очереди';
      case 'downloading': return 'Скачивается';
      case 'ready': return 'Готов к просмотру';
      case 'error': return 'Ошибка';
      case 'pending_approval': return 'Ждёт одобрения админа';
      case 'rejected': return 'Отклонено';
      default: return o.status;
    }
  }

  /** Заказ по событию ленты — для кнопок «Смотреть»/статуса. */
  orderOf(ev: ActivityEvent): Order | undefined {
    return this.orders().find((o) => o.titleId === ev.titleId && o.status === 'ready');
  }

  /** Иконка и подпись события ленты. */
  eventMeta(ev: ActivityEvent): { icon: string; label: string } {
    switch (ev.type) {
      case 'watch': return { icon: '▶', label: 'Смотрел' };
      case 'order': return { icon: '⬇️', label: 'Заказал' };
      case 'favorite': return { icon: '❤️', label: 'В избранное' };
      case 'magnet': return { icon: '🧲', label: 'Скачал magnet' };
      default: return { icon: '•', label: ev.type };
    }
  }

  /** Читаемая дата события. */
  fmtEventTime(iso: string): string {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    const diff = Date.now() - d.getTime();
    if (diff < 60_000) return 'только что';
    if (diff < 3600_000) return `${Math.floor(diff / 60_000)} мин назад`;
    if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} ч назад`;
    return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' });
  }
}