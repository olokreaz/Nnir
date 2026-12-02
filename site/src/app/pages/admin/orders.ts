import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink } from '@angular/router';
import { FormsModule } from '@angular/forms';
import { Subscription, interval, switchMap } from 'rxjs';
import { OrdersService, AdminOrder, TorrentAlt } from '../../services/orders.service';
import { apiErrors } from '../../services/auth.service';

/**
 * История заказов (/admin/orders): все загрузки, их статусы, прогресс. Тяжёлые (>50 ГБ)
 * уходят в pending_approval и не качаются, пока админ их не одобрит — тут можно
 * выбрать аналог (другую копию тайтла) или отклонить.
 */
@Component({
  selector: 'app-admin-orders',
  imports: [DatePipe, FormsModule, RouterLink],
  templateUrl: './orders.html',
})
export class AdminOrdersComponent implements OnInit, OnDestroy {
  protected readonly orders = signal<AdminOrder[]>([]);
  protected readonly loading = signal(true);
  protected readonly error = signal('');
  protected readonly busy = signal(''); // id заказа, с которым идёт операция

  /** выбор аналога по заказу (magnet) при одобрении. */
  protected readonly pick = new Map<string, string>();

  private readonly ordersSvc = inject(OrdersService);
  private readonly subs = new Subscription();

  ngOnInit(): void {
    this.refresh();
    // авто-обновление, пока есть активные заказы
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
    return this.ordersSvc.adminAll();
  }

  refresh(): void {
    this.subs.add(
      this.ordersSvc.adminAll().pipe(apiErrors()).subscribe({
        next: (list) => {
          this.orders.set(list);
          this.loading.set(false);
        },
        error: () => {
          this.loading.set(false);
          this.error.set('Не удалось загрузить панель (нужны права админа).');
        },
      }),
    );
  }

  hasActive(): boolean {
    return this.orders().some(
      (o) => o.status === 'queued' || o.status === 'downloading' || o.status === 'pending_approval',
    );
  }

  approve(o: AdminOrder): void {
    const magnet = this.pick.get(o.id) || '';
    this.busy.set(o.id);
    this.subs.add(
      this.ordersSvc.approve(o.id, magnet).subscribe((ok) => {
        this.busy.set('');
        if (ok) this.refresh();
      }),
    );
  }

  reject(o: AdminOrder): void {
    this.busy.set(o.id);
    this.subs.add(
      this.ordersSvc.reject(o.id).subscribe((ok) => {
        this.busy.set('');
        if (ok) this.refresh();
      }),
    );
  }

  /** Админ удаляет заказ вместе с файлами. */
  deleteOrder(o: AdminOrder): void {
    if (!confirm(`Удалить заказ «${o.title || o.id}» и файлы с диска?`)) return;
    this.busy.set(o.id);
    this.subs.add(
      this.ordersSvc.adminDelete(o.id).subscribe((ok) => {
        this.busy.set('');
        if (ok) this.refresh();
      }),
    );
  }

  pct(o: AdminOrder): number {
    return Math.round((o.progress ?? 0) * 100);
  }

  fmtSize(o: AdminOrder): string {
    return AdminOrdersComponent.bytes(o.fileSize ?? 0);
  }

  /** Размер раздачи (заявленный трекером). */
  fmtTorrentSize(o: AdminOrder): string {
    return AdminOrdersComponent.bytes(o.torrentSize ?? 0);
  }

  static bytes(b: number): string {
    if (!b) return '';
    const u = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0, v = b;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(1)} ${u[i]}`;
  }

  /** Для шаблона: размер файла из составного списка. */
  fileSize(f: { name: string; size: number }): string {
    return AdminOrdersComponent.bytes(f.size);
  }

  statusLabel(o: AdminOrder): string {
    switch (o.status) {
      case 'queued': return 'В очереди';
      case 'downloading': return 'Скачивается';
      case 'ready': return 'Готов';
      case 'error': return 'Ошибка';
      case 'pending_approval': return 'Ждёт одобрения';
      case 'rejected': return 'Отклонён';
      default: return o.status;
    }
  }
}