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

/** Один срез истории (см. stats_snapshots в nnir_core). */
export interface StatsPoint {
  /** Время среза, UTC ISO-8601. */
  t: string;
  users: number;
  admins: number;
  banned: number;
  titles: number;
  favorites: number;
  comments: number;
  watch: number;
  orders: number;
  active: number;
  pending: number;
  ready: number;
  errors: number;
  rejected: number;
  bytes: number;
  jobsQueued: number;
  jobsRunning: number;
  jobsErrors: number;
  newUsers: number;
  newTitles: number;
  newOrders: number;
  activity?: Record<string, number>;
}

/** История срезов, агрегированная по корзинам (1h / 6h / 1d). */
export interface StatsHistory {
  range: string;
  bucket: string;
  points: StatsPoint[];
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

  /** История срезов для графиков: 24 ч / 7 дней / 30 дней. */
  history(range: string): Observable<StatsHistory | null> {
    return this.http
      .get<StatsHistory>('/api/admin/stats/history', { params: { range } })
      .pipe(apiErrors(), catchError(() => of(null)));
  }

  /** Срез для модели в JSON (текстом, чтобы скачать/показать как есть). */
  exportJson(range: string): Observable<string> {
    return this.http.get('/api/admin/stats/export', {
      params: { range, format: 'json' },
      responseType: 'text',
    });
  }

  /** Тот же срез таблицами — удобно вставить в чат. */
  exportMarkdown(range: string): Observable<string> {
    return this.http.get('/api/admin/stats/export', {
      params: { range, format: 'markdown' },
      responseType: 'text',
    });
  }

  /** Снять срез прямо сейчас (не ждать пятнадцати минут). */
  snapshot(): Observable<StatsPoint | null> {
    return this.http.post<{ snapshot: StatsPoint }>('/api/admin/stats/snapshot', {}).pipe(
      apiErrors(),
      map((r) => r.snapshot ?? null),
      catchError(() => of(null)),
    );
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
