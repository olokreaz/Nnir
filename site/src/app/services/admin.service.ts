import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable, catchError, map, of } from 'rxjs';
import { apiErrors } from './auth.service';

/** Счётчики дашборда админки (собирает data-сервис). */
export interface AdminStats {
  users: number;
  admins: number;
  banned: number;
  titles: number;
  orders: number;
  active: number;
  pending: number;
  ready: number;
  errors: number;
  rejected: number;
  /** Реальный объём папок заказов (видео, веб-копии, HLS, превью). */
  bytes: number;
  /** Сумма размеров файлов из метаданных заказов (все серии). */
  filesBytes: number;
  /** Сумма file_size — только основной файл каждого заказа. */
  mainBytes: number;
  jobsQueued: number;
  jobsRunning: number;
  jobsErrors: number;
}

/** Строка списка пользователей в админке. */
export interface AdminUser {
  id: string;
  name: string;
  email: string;
  isAdmin: boolean;
  banned: boolean;
  createdAt: string;
  orders: number;
  lastSeen?: string;
}

/**
 * Админские данные (дашборд и пользователи). Заказы остались в OrdersService —
 * они нужны и обычному пользователю, а это только для админа.
 */
@Injectable({ providedIn: 'root' })
export class AdminService {
  private readonly http = inject(HttpClient);

  stats(): Observable<AdminStats | null> {
    return this.http
      .get<AdminStats>('/api/admin/stats')
      .pipe(apiErrors(), catchError(() => of(null)));
  }

  users(q: string, onlyAdmins: boolean, onlyOrdered: boolean): Observable<AdminUser[]> {
    const params: Record<string, string> = {};
    if (q.trim()) params['q'] = q.trim();
    if (onlyAdmins) params['admins'] = '1';
    if (onlyOrdered) params['ordered'] = '1';
    return this.http.get<{ users: AdminUser[] }>('/api/admin/users', { params }).pipe(
      apiErrors(),
      map((r) => r.users ?? []),
      catchError(() => of([] as AdminUser[])),
    );
  }

  setFlags(id: string, flags: { isAdmin?: boolean; banned?: boolean }): Observable<AdminUser | null> {
    return this.http.patch<{ user: AdminUser }>(`/api/admin/users/${id}`, flags).pipe(
      apiErrors(),
      map((r) => r.user),
      catchError(() => of(null)),
    );
  }
}
