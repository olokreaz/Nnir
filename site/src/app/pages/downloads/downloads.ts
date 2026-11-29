import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink, ActivatedRoute } from '@angular/router';
import { Subscription, interval, switchMap } from 'rxjs';
import { OrdersService, Order } from '../../services/orders.service';
import { apiErrors } from '../../services/auth.service';
import { WatchHistoryService } from '../../services/watch-history.service';
import { TokenStore } from '../../services/token-store';

/**
 * «Мои загрузки»: очередь заказов + встроенный плеер.
 * Опрос /api/orders каждые 3 с, пока есть активные (queued/downloading) заказы —
 * прогресс движется, затем статусы застывают. По готовности файл уходит в <video>.
 */
@Component({
  selector: 'app-downloads',
  imports: [DatePipe, RouterLink],
  templateUrl: './downloads.html',
})
export class DownloadsComponent implements OnInit, OnDestroy {
  protected readonly orders = signal<Order[]>([]);
  protected readonly loading = signal(true);
  protected readonly playing = signal<Order | null>(null); // открытый в плеере заказ
  protected readonly videoUrl = signal<string | null>(null); // ObjectURL (блоб с токеном)
  protected readonly videoError = signal('');
  protected readonly hasActive = signal(false);
  protected readonly resumePos = signal(0);

  private readonly ordersSvc = inject(OrdersService);
  private readonly watch = inject(WatchHistoryService);
  private readonly route = inject(ActivatedRoute);
  private readonly tokens = inject(TokenStore);
  private readonly subs = new Subscription();
  private lastSaved = 0; // защита от частых записей при движении ползунка
  private playAfterLoad: string | null = null; // автозапуск по ?play=<orderId>

  ngOnInit(): void {
    // «▶ Смотреть» со страницы тайтла ведёт сюда с ?play=<id> — открыть сразу.
    this.subs.add(
      this.route.queryParamMap.subscribe((q) => {
        this.playAfterLoad = q.get('play');
        if (this.playAfterLoad && this.orders().length) this.tryAutoPlay();
      }),
    );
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
   *  Range-запросы, файл не грузится целиком в память (блоб не годится для ГБ). */
  play(o: Order): void {
    if (o.status !== 'ready') return;
    this.videoError.set('');
    this.playing.set(o);
    this.videoUrl.set(this.ordersSvc.streamUrl(o.id));
    // Если позиция уже сохранялась — начнём с неё (продолжить просмотр).
    const saved = this.watch.snapshot().find((w) => w.titleId === o.titleId);
    this.resumePos.set(saved?.position ?? 0);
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
    const v = e.target as HTMLVideoElement;
    if (!v || !this.playing()) return;
    const now = Date.now();
    if (now - this.lastSaved < 5000) return;
    this.lastSaved = now;
    const o = this.playing()!;
    this.watch.savePosition(o.titleId, o.episode || 1, Math.floor(v.currentTime), Math.floor(v.duration || 0));
  }

  /** Серых-спасение при закрытии: фиксируем финальную позицию. */
  onPause(e: Event): void {
    const v = e.target as HTMLVideoElement;
    if (!v || !this.playing()) return;
    const o = this.playing()!;
    this.watch.savePosition(o.titleId, o.episode || 1, Math.floor(v.currentTime), Math.floor(v.duration || 0));
  }

  /** Скачок к сохранённой позиции при загрузке метаданных видео. */
  onMeta(e: Event): void {
    const v = e.target as HTMLVideoElement;
    if (v && this.resumePos() > 2 && v.duration) {
      v.currentTime = Math.min(this.resumePos(), v.duration - 1);
    }
  }

  closePlayer(): void {
    if (this.videoUrl()) URL.revokeObjectURL(this.videoUrl()!);
    this.videoUrl.set(null);
    this.playing.set(null);
  }

  /** Процент готовности для статуса downloading. */
  pct(o: Order): number {
    return Math.round((o.progress ?? 0) * 100);
  }

  /** URL превью-кадра (тоже ?token=… — <img> не умеет Bearer-заголовок). */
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
}