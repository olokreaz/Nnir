import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import { AdminService, AdminUser } from '../../services/admin.service';

/**
 * Пользователи (/admin/users): поиск по имени/email, фильтры, выдача прав
 * админа и блокировка входа. Себя менять нельзя — иначе легко остаться без
 * единственного админа (сервер это тоже проверяет).
 */
@Component({
  selector: 'app-admin-users',
  imports: [DatePipe, RouterLink],
  templateUrl: './users.html',
})
export class AdminUsersComponent implements OnInit, OnDestroy {
  protected readonly users = signal<AdminUser[]>([]);
  protected readonly loading = signal(true);
  protected readonly error = signal('');
  protected readonly busy = signal('');
  protected readonly query = signal('');
  protected readonly onlyAdmins = signal(false);
  protected readonly onlyOrdered = signal(false);

  private readonly admin = inject(AdminService);
  private readonly subs = new Subscription();
  private timer: ReturnType<typeof setTimeout> | null = null;

  ngOnInit(): void {
    this.load();
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
    if (this.timer) clearTimeout(this.timer);
  }

  load(): void {
    this.loading.set(true);
    this.subs.add(
      this.admin.users(this.query(), this.onlyAdmins(), this.onlyOrdered()).subscribe((list) => {
        this.users.set(list);
        this.loading.set(false);
      }),
    );
  }

  /** Поиск с задержкой: не дёргаем сервер на каждую букву. */
  onSearch(e: Event): void {
    this.query.set((e.target as HTMLInputElement).value);
    if (this.timer) clearTimeout(this.timer);
    this.timer = setTimeout(() => this.load(), 300);
  }

  toggleAdmins(e: Event): void {
    this.onlyAdmins.set((e.target as HTMLInputElement).checked);
    this.load();
  }

  toggleOrdered(e: Event): void {
    this.onlyOrdered.set((e.target as HTMLInputElement).checked);
    this.load();
  }

  setAdmin(u: AdminUser): void {
    const grant = !u.isAdmin;
    if (grant && !confirm(`Выдать ${u.name} права администратора?`)) return;
    if (!grant && !confirm(`Снять права администратора с ${u.name}?`)) return;
    this.patch(u, { isAdmin: grant });
  }

  setBanned(u: AdminUser): void {
    const ban = !u.banned;
    if (ban && !confirm(`Заблокировать вход для ${u.name}? Все его сессии будут закрыты.`)) return;
    if (!ban && !confirm(`Разблокировать ${u.name}?`)) return;
    this.patch(u, { banned: ban });
  }

  private patch(u: AdminUser, flags: { isAdmin?: boolean; banned?: boolean }): void {
    this.busy.set(u.id);
    this.error.set('');
    this.subs.add(
      this.admin.setFlags(u.id, flags).subscribe((updated) => {
        this.busy.set('');
        if (!updated) {
          this.error.set('Не удалось сохранить: проверьте права админа.');
          return;
        }
        this.users.update((list) => list.map((x) => (x.id === updated.id ? { ...x, ...updated } : x)));
      }),
    );
  }

  fmtDate(iso?: string): string {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '—' : d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric' });
  }

  fmtAgo(iso?: string): string {
    if (!iso) return 'ничего не делал';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '—';
    const diff = Date.now() - d.getTime();
    if (diff < 60_000) return 'только что';
    if (diff < 3600_000) return `${Math.floor(diff / 60_000)} мин назад`;
    if (diff < 86400_000) return `${Math.floor(diff / 3600_000)} ч назад`;
    return `${Math.floor(diff / 86400_000)} дн назад`;
  }
}
