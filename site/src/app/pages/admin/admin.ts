import { Component, OnInit, inject, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { AdminService, AdminStats } from '../../services/admin.service';

/**
 * Дашборд админки (/admin): только сводка — пользователи, каталог, заказы и
 * очередь медиа. История заказов уехала на /admin/orders, чтобы панель не
 * начиналась с простыни чужих загрузок.
 */
@Component({
  selector: 'app-admin',
  imports: [RouterLink],
  templateUrl: './admin.html',
})
export class AdminComponent implements OnInit {
  protected readonly stats = signal<AdminStats | null>(null);
  protected readonly loading = signal(true);
  protected readonly error = signal('');

  private readonly admin = inject(AdminService);

  ngOnInit(): void {
    this.load();
  }

  load(): void {
    this.loading.set(true);
    this.admin.stats().subscribe((s) => {
      this.loading.set(false);
      if (!s) {
        this.error.set('Не удалось собрать статистику (нужны права админа).');
        return;
      }
      this.error.set('');
      this.stats.set(s);
    });
  }

  bytes(n: number): string {
    if (!n) return '0 Б';
    const u = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0, v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(1)} ${u[i]}`;
  }
}
