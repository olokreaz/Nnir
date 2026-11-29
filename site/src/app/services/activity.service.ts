import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { BehaviorSubject, Observable, of, tap } from 'rxjs';
import { apiErrors } from './auth.service';
import { TokenStore } from './token-store';

/** Событие ленты «Недавние». */
export interface ActivityEvent {
  type: 'watch' | 'order' | 'favorite' | 'magnet';
  titleId: string;
  detail: string;
  createdAt: string;
}

/**
 * Лента «Недавние»: последние взаимодействия пользователя (просмотры, заказы,
 * избранное, magnet-клики). Читается с сервера; запись событий — отдельные
 * POST /api/activity (для magnet-кликов; просмотры/заказы/лайки логируются
 * самими эндпоинтами).
 */
@Injectable({ providedIn: 'root' })
export class ActivityService {
  private readonly http = inject(HttpClient);
  private readonly tokens = inject(TokenStore);

  private readonly events$ = new BehaviorSubject<ActivityEvent[]>([]);

  readonly events = this.events$.asObservable();

  /** Загрузить ленту (guest — пусто). */
  load(): void {
    if (!this.tokens.get()) {
      this.events$.next([]);
      return;
    }
    this.http.get<ActivityEvent[]>('/api/activity').pipe(apiErrors()).subscribe({
      next: (list) => this.events$.next(list),
      error: () => this.events$.next([]),
    });
  }

  /** Записать событие (magnet-клик). Просмотры/заказы/лайки — на сервере. */
  log(type: ActivityEvent['type'], titleId: string, detail = ''): Observable<void> {
    if (!this.tokens.get()) return of(undefined);
    return this.http
      .post<void>('/api/activity', { type, titleId, detail })
      .pipe(
        apiErrors(),
        tap(() => {
          // Локально добавляем в начало — лента обновляется без перезагрузки.
          const cur = this.events$.getValue();
          this.events$.next([{
            type, titleId, detail, createdAt: new Date().toISOString(),
          }, ...cur].slice(0, 50));
        }),
      );
  }
}
