import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { BehaviorSubject, Observable, map, of, tap } from 'rxjs';
import { WatchProgress } from '../models/comment';
import { apiErrors } from './auth.service';
import { TokenStore } from './token-store';

/**
 * История просмотра для ленты «Продолжить просмотр» (ПР3): на сервере,
 * привязка к пользователю.
 *   GET  /api/watch  → [{titleId, progress, updatedAt}, …] (макс 8)
 *   POST /api/watch  → сохранить прогресс
 * Гость не имеет истории — лента просто пустая (no-op).
 */
@Injectable({ providedIn: 'root' })
export class WatchHistoryService {
  private readonly http = inject(HttpClient);
  private readonly tokens = inject(TokenStore);

  private readonly progress$ = new BehaviorSubject<WatchProgress[]>([]);

  readonly progress = this.progress$.asObservable();

  constructor() {
    this.load();
  }

  private load(): void {
    if (!this.tokens.get()) {
      this.progress$.next([]);
      return;
    }
    this.http.get<WatchProgress[]>('/api/watch').pipe(apiErrors()).subscribe({
      next: (p) => this.progress$.next(p),
      error: () => this.progress$.next([]),
    });
  }

  /** Отметить просмотр тайтла (вызывается при открытии детальной). */
  touch(titleId: string, progress = 5): Observable<void> {
    if (!this.tokens.get()) return of(undefined);

    const list = this.progress$.getValue();
    const rest = list.filter((w) => w.titleId !== titleId);
    const next = [{ titleId, progress, episode: 1, position: 0, duration: 0, updatedAt: new Date().toISOString() }, ...rest].slice(0, 8);
    this.progress$.next(next);

    return this.http
      .post<void>('/api/watch', { titleId, progress })
      .pipe(apiErrors(), map(() => undefined));
  }

  /** Точная позиция из плеера: серия + секунда видео + длительность. */
  savePosition(titleId: string, episode: number, position: number, duration: number): void {
    if (!this.tokens.get()) return;
    const pct = duration > 0 ? Math.min(100, Math.round((position / duration) * 100)) : 0;
    const list = this.progress$.getValue();
    const rest = list.filter((w) => w.titleId !== titleId);
    this.progress$.next([{ titleId, progress: pct, episode, position, duration, updatedAt: new Date().toISOString() }, ...rest].slice(0, 8));
    this.http
      .post<void>('/api/watch', { titleId, progress: pct, episode, position, duration })
      .pipe(apiErrors())
      .subscribe();
  }

  /** Тайтлы из истории (id + прогресс), свежие сверху. */
  snapshot(): WatchProgress[] {
    return this.progress$.getValue();
  }
}