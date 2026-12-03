import {
  Component,
  CUSTOM_ELEMENTS_SCHEMA,
  OnDestroy,
  OnInit,
  computed,
  inject,
  signal,
} from '@angular/core';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { HttpClient } from '@angular/common/http';
import { Subscription, combineLatest, fromEvent } from 'rxjs';
import { OrdersService, Order } from '../../services/orders.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { TokenStore } from '../../services/token-store';
import { isBrowserRuntime } from '../../services/browser-globals';
import { apiErrors } from '../../services/auth.service';
import { VideoPlayerComponent } from '../../components/video-player/video-player';

export interface Chapter { title: string; start: number; end: number; dur: number }

/**
 * Страница просмотра /watch/{заказ}?episode=N — отдельный маршрут вместо
 * плеера-оверлея на /downloads. Серия живёт в query-параметре: обновление
 * страницы возвращает ровно в тот же эпизод, а «Назад»/Esc уводит в загрузки
 * и больше не открывает плеер сам.
 */
@Component({
  selector: 'app-watch',
  imports: [RouterLink, VideoPlayerComponent],
  templateUrl: './watch.html',
  schemas: [CUSTOM_ELEMENTS_SCHEMA],
})
export class WatchComponent implements OnInit, OnDestroy {
  protected readonly order = signal<Order | null>(null);
  protected readonly videoUrl = signal<string | null>(null);
  protected readonly videoError = signal('');
  protected readonly notFound = signal(false);
  protected readonly resumePos = signal(0);
  protected readonly resumePrompt = signal<number | null>(null);
  protected readonly curEp = signal<number>(0);
  protected readonly chapters = signal<Chapter[]>([]);
  protected readonly chaptersSrc = signal('');

  /** Озвучки текущей серии: их знает data (ffprobe), по ним строится меню. */
  protected readonly episodeAudio = computed(() => {
    const o = this.order();
    if (!o) return [];
    return o.mediaInfo?.episodes?.[String(this.curEp())]?.audio ?? [];
  });

  private readonly ordersSvc = inject(OrdersService);
  private readonly watch = inject(WatchHistoryService);
  private readonly tokens = inject(TokenStore);
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly http = inject(HttpClient);
  private readonly subs = new Subscription();
  private lastSaved = 0;
  private resumeVideoUrl = '';
  private withResume = false; // оверлей «продолжить» показываем один раз

  ngOnInit(): void {
    if (isBrowserRuntime) {
      this.subs.add(
        fromEvent<KeyboardEvent>(document, 'keydown').subscribe((e) => {
          if (e.key === 'Escape') this.back();
        }),
      );
      this.subs.add(fromEvent(document, 'pagehide').subscribe(() => this.savePosNow()));
    }

    this.subs.add(
      combineLatest([this.route.paramMap, this.route.queryParamMap]).subscribe(([pm, qm]) => {
        const id = pm.get('id') ?? '';
        const epRaw = Number(qm.get('episode') ?? qm.get('ep') ?? NaN);
        const ep = Number.isFinite(epRaw) && epRaw > 0 ? epRaw : null;
        if (!this.order() || this.order()!.id !== id) {
          this.loadOrder(id, ep);
        } else if (ep !== null && ep !== this.curEp()) {
          // Клик по рельсе уже сменил адрес — просто переключаем видео.
          this.applyEpisode(ep, false);
        }
      }),
    );
  }

  ngOnDestroy(): void {
    this.savePosNow();
    this.subs.unsubscribe();
  }

  private loadOrder(id: string, ep: number | null): void {
    this.subs.add(
      this.ordersSvc.byId(id).subscribe((o) => {
        if (!o || o.status !== 'ready') {
          this.notFound.set(true);
          return;
        }
        this.order.set(o);
        this.notFound.set(false);
        const saved = this.watch.snapshot().find((w) => w.titleId === o.titleId);
        const first = o.files?.[0]?.episode ?? 0;
        this.withResume = true;
        this.applyEpisode(ep ?? saved?.episode ?? first, true);
      }),
    );
  }

  /**
   * Показать серию: подменить источник, главы и (по желанию) спросить про
   * продолжение. Адрес меняет selectEpisode — так URL остаётся источником
   * правды, а перезагрузка открывает ту же серию.
   */
  private applyEpisode(ep: number, allowResume: boolean): void {
    const o = this.order();
    if (!o) return;
    const saved = this.watch.snapshot().find((w) => w.titleId === o.titleId && w.episode === ep);
    const url = this.sourceFor(o, ep);
    this.curEp.set(ep);
    this.resumePrompt.set(null);
    this.resumePos.set(saved?.position ?? 0);
    // Предлагаем продолжить только при первом входе и только если реально
    // остановились в середине (последние 5 секунд = досмотрено).
    if (allowResume && this.withResume && saved?.duration &&
        this.resumePos() > 3 && this.resumePos() < saved.duration - 5) {
      this.resumePrompt.set(this.resumePos());
      this.resumeVideoUrl = url;
    } else {
      this.videoUrl.set(url);
      this.applyPrefsDelayed();
    }
    this.withResume = false;
    this.loadChapters(o, ep);
  }

  selectEpisode(ep: number): void {
    const o = this.order();
    if (!o) return;
    this.savePosNow();
    this.router.navigate(['/watch', o.id], { queryParams: { episode: ep } });
  }

  /** Назад в загрузки: сохранить позицию и уйти со страницы плеера. */
  back(): void {
    this.savePosNow();
    this.router.navigate(['/downloads']);
  }

  startOver(): void {
    this.resumePrompt.set(null);
    this.resumePos.set(0);
    this.videoUrl.set(this.resumeVideoUrl || this.sourceFor(this.order()!, this.curEp()));
    this.applyPrefsDelayed();
  }

  resumePlay(): void {
    const pos = this.resumePrompt();
    this.resumePrompt.set(null);
    this.videoUrl.set(this.resumeVideoUrl || this.sourceFor(this.order()!, this.curEp()));
    this.resumePos.set(pos ?? 0);
    this.applyPrefsDelayed();
  }

  private applyPrefsDelayed(): void {
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const p = document.querySelector('media-player') as
          | (HTMLElement & { volume: number; playbackRate: number })
          | null;
        if (!p) return;
        const vol = Number(localStorage.getItem('nnir:volume'));
        if (Number.isFinite(vol) && vol >= 0 && vol <= 1) p.volume = vol;
        const rate = Number(localStorage.getItem('nnir:rate'));
        if (Number.isFinite(rate) && rate > 0 && rate <= 3) p.playbackRate = rate;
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

  private hlsFor(o: Order, ep: number): string | null {
    const path = o.mediaInfo?.episodes?.[String(ep)]?.hls;
    if (!path) return null;
    const t = this.tokens?.get?.() ?? null;
    return t ? `${path}?token=${encodeURIComponent(t)}` : path;
  }

  private sourceFor(o: Order, ep: number): string {
    return this.hlsFor(o, ep) ?? this.streamFor(o, ep);
  }

  private streamFor(o: Order, ep: number): string {
    const base = this.ordersSvc.streamUrl(o.id);
    return `${base}${base.includes('?') ? '&' : '?'}episode=${ep}`;
  }

  private vidTime(e: Event): number {
    const d = (e as CustomEvent).detail;
    if (typeof d === 'number') return d;
    const p = (e.target as HTMLElement | null) as { currentTime?: number } | null;
    return p?.currentTime ?? 0;
  }

  onTime(e: Event): void {
    if (!this.order()) return;
    const now = Date.now();
    if (now - this.lastSaved < 5000) return;
    this.lastSaved = now;
    const o = this.order()!;
    const t = this.vidTime(e);
    const d = (document.querySelector('media-player') as { duration?: number } | null)?.duration ?? 0;
    this.watch.savePosition(o.titleId, this.curEp(), Math.floor(t), Math.floor(d));
  }

  onPause(e: Event): void {
    if (!this.order()) return;
    const o = this.order()!;
    const t = this.vidTime(e);
    const d = (document.querySelector('media-player') as { duration?: number } | null)?.duration ?? 0;
    this.watch.savePosition(o.titleId, this.curEp(), Math.floor(t), Math.floor(d));
  }

  onMeta(e: Event): void {
    const d = (e as CustomEvent).detail;
    const duration = typeof d === 'number' ? d : (d as { duration?: number } | null)?.duration ?? 0;
    const p = document.querySelector('media-player') as { currentTime?: number } | null;
    if (p && this.resumePos() > 2 && duration) {
      p.currentTime = Math.min(this.resumePos(), duration - 1);
    }
  }

  private savePosNow(): void {
    if (!this.order() || !this.videoUrl()) return;
    const p = document.querySelector('media-player') as ({ currentTime?: number; duration?: number } | null);
    if (!p) return;
    this.watch.savePosition(
      this.order()!.titleId,
      this.curEp(),
      Math.floor(p.currentTime ?? 0),
      Math.floor(p.duration ?? 0),
    );
  }

  loadChapters(o: Order, ep: number): void {
    this.chapters.set([]);
    this.chaptersSrc.set('');
    const t = this.tokens?.get?.() ?? null;
    const q = t ? `?episode=${ep}&token=${encodeURIComponent(t)}` : `?episode=${ep}`;
    this.http
      .get<Chapter[]>(`/api/stream/${o.id}/chapters${q}`)
      .pipe(apiErrors())
      .subscribe({
        next: (ch) => {
          const list = Array.isArray(ch) ? ch : [];
          this.chapters.set(list);
          if (list.length > 1) this.chaptersSrc.set(`/api/stream/${o.id}/chapters.vtt${q}`);
        },
        error: () => this.chapters.set([]),
      });
  }

  seekChapter(start: number): void {
    const p = document.querySelector('media-player') as ({ currentTime?: number } | null);
    if (p) p.currentTime = start;
  }

  onVolume(e: Event): void {
    const d = (e as CustomEvent).detail;
    const v = typeof d === 'number' ? d : (d as { volume?: number } | null)?.volume;
    if (typeof v === 'number') localStorage.setItem('nnir:volume', String(v));
  }

  onRate(e: Event): void {
    const d = (e as CustomEvent).detail;
    const r = typeof d === 'number' ? d : (d as { playbackRate?: number } | null)?.playbackRate;
    if (typeof r === 'number') localStorage.setItem('nnir:rate', String(r));
  }

  episodes(o: Order | null): { label: string; episode: number }[] {
    if (!o || !o.files || o.files.length <= 1) return [];
    return o.files.map((f) => ({ label: f.label || `E${f.episode}`, episode: f.episode || 0 }));
  }

  curEpLabel(): string {
    const o = this.order();
    if (!o) return '';
    const f = (o.files ?? []).find((x) => x.episode === this.curEp());
    return f?.label ?? `E${String(this.curEp()).padStart(2, '0')}`;
  }

  fmtSec(sec: number): string {
    if (!Number.isFinite(sec) || sec < 0) return '0:00';
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    return h
      ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
      : `${m}:${String(s).padStart(2, '0')}`;
  }

  fmtResume(sec: number): string {
    return this.fmtSec(sec);
  }

  episodePreviewUrl(o: Order, ep: number): string {
    const t = this.tokens.get();
    const query = new URLSearchParams({ episode: String(ep) });
    if (t) query.set('token', t);
    return `/api/stream/${encodeURIComponent(o.id)}/episode-preview?${query.toString()}`;
  }
}
