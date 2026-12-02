import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink, ActivatedRoute, Router } from '@angular/router';
import { Subscription, interval, switchMap } from 'rxjs';
import { OrdersService, Order } from '../../services/orders.service';
import { ActivityService, ActivityEvent } from '../../services/activity.service';
import { apiErrors } from '../../services/auth.service';
import { TokenStore } from '../../services/token-store';

/**
 * «Недавние»: лента последних взаимодействий (посмотрел, заказал, в избранное,
 * скачал magnet) + статусы загрузок. Плеер живёт на отдельном маршруте
 * /watch/{id}?episode=N: раньше он открывался поверх этой страницы, и после
 * выхода обновление страницы возвращало обратно в плеер.
 */
@Component({
  selector: 'app-downloads',
  imports: [DatePipe, RouterLink],
  templateUrl: './downloads.html',
})
export class DownloadsComponent implements OnInit, OnDestroy {
  protected readonly orders = signal<Order[]>([]);
  protected readonly events = signal<ActivityEvent[]>([]);
  protected readonly loading = signal(true);
  protected readonly hasActive = signal(false);

  private readonly ordersSvc = inject(OrdersService);
  private readonly activitySvc = inject(ActivityService);
  private readonly tokens = inject(TokenStore);
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly subs = new Subscription();

  ngOnInit(): void {
    // Старые ссылки со страницы тайтла: /downloads?play=<id>&ep=<N> —
    // переводим на страницу просмотра, чтобы плеер не открывался здесь.
    this.subs.add(
      this.route.queryParamMap.subscribe((q) => {
        const id = q.get('play');
        if (!id) return;
        const epRaw = Number(q.get('ep') ?? NaN);
        const episode = Number.isFinite(epRaw) && epRaw > 0 ? epRaw : null;
        this.router.navigate(['/watch', id], {
          queryParams: episode ? { episode } : {},
          replaceUrl: true,
        });
      }),
    );
    this.activitySvc.load();
    this.subs.add(this.activitySvc.events.subscribe((ev) => this.events.set(ev)));
    this.refresh();
    this.subs.add(
      interval(3000)
        .pipe(switchMap(() => (this.hasActive() ? this.refresh$() : [])))
        .subscribe(),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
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
        },
        error: () => this.loading.set(false),
      }),
    );
  }

  cancel(o: Order): void {
    if (!confirm(`Удалить заказ «${o.title || o.titleId}» и скачанные файлы?`)) return;
    this.subs.add(this.ordersSvc.cancel(o.id).subscribe(() => this.refresh()));
  }

  /** Процент готовности для статуса downloading. */
  pct(o: Order): number {
    return Math.round((o.progress ?? 0) * 100);
  }

  /** URL превью-кадра заказа (?token=… — <img> не умеет Bearer-заголовок). */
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
