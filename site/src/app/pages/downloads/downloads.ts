import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe, NgTemplateOutlet } from '@angular/common';
import { RouterLink, Router, ActivatedRoute } from '@angular/router';
import { Subscription, interval, switchMap } from 'rxjs';
import { OrdersService, Order } from '../../services/orders.service';
import { apiErrors } from '../../services/auth.service';
import { TokenStore } from '../../services/token-store';

/**
 * «Загрузки» (/downloads): только заказы и их статусы — активные, готовые и
 * проблемные. Лента действий уехала на /activity: одна страница из двух разных
 * списков читалась как свалка.
 */
@Component({
  selector: 'app-downloads',
  imports: [DatePipe, RouterLink, NgTemplateOutlet],
  templateUrl: './downloads.html',
})
export class DownloadsComponent implements OnInit, OnDestroy {
  protected readonly orders = signal<Order[]>([]);
  protected readonly loading = signal(true);
  protected readonly active = signal<Order[]>([]);
  protected readonly ready = signal<Order[]>([]);
  protected readonly failed = signal<Order[]>([]);

  private readonly ordersSvc = inject(OrdersService);
  private readonly tokens = inject(TokenStore);
  private readonly router = inject(Router);
  private readonly route = inject(ActivatedRoute);
  private readonly subs = new Subscription();

  ngOnInit(): void {
    // Старые ссылки со страницы тайтла: /downloads?play=<id>&ep=<N> —
    // переводим на страницу просмотра.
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
          this.active.set(list.filter((o) => o.status === 'queued' || o.status === 'downloading' || o.status === 'pending_approval'));
          this.ready.set(list.filter((o) => o.status === 'ready'));
          this.failed.set(list.filter((o) => o.status === 'error' || o.status === 'rejected'));
          this.loading.set(false);
          list.forEach((o) => this.ordersSvc.remember(o));
        },
        error: () => this.loading.set(false),
      }),
    );
  }

  private hasActive(): boolean {
    return this.orders().some((o) => o.status === 'queued' || o.status === 'downloading');
  }

  cancel(o: Order): void {
    if (!confirm(`Удалить заказ «${o.title || o.titleId}» и скачанные файлы?`)) return;
    this.subs.add(this.ordersSvc.cancel(o.id).subscribe(() => this.refresh()));
  }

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

  /** Классы бейджа статуса целиком — [class] заменяет атрибут, а не дополняет. */
  statusClass(o: Order): string {
    const base = 'px-2 py-0.5 rounded-full border text-[11px] font-semibold ';
    switch (o.status) {
      case 'ready': return base + 'bg-emerald-500/15 text-emerald-400 border-emerald-500/40';
      case 'error':
      case 'rejected': return base + 'bg-rose-500/15 text-rose-400 border-rose-500/40';
      case 'pending_approval': return base + 'bg-amber-500/15 text-amber-400 border-amber-500/40';
      case 'downloading': return base + 'bg-sky-500/15 text-sky-400 border-sky-500/40';
      default: return base + 'bg-surface2 text-mute border-border';
    }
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
