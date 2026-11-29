import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Router } from '@angular/router';
import { BehaviorSubject, Observable, catchError, map, of } from 'rxjs';
import { apiErrors, AuthService } from './auth.service';
import { TokenStore } from './token-store';

/**
 * Лайки/избранное (ПР3): живут на сервере.
 *   GET  /api/favorites            → {ids: string[]}
 *   POST /api/titles/{id}/like     → {liked, likes}
 * Публичный интерфейс не изменился (ids/isFavorite/toggle→boolean), поэтому
 * карточка и страницы избранного не трогались. Для гостя лайк недоступен:
 * мягко уводим на /auth.
 */
@Injectable({ providedIn: 'root' })
export class FavoritesService {
  private readonly http = inject(HttpClient);
  private readonly tokens = inject(TokenStore);
  private readonly router = inject(Router);
  private readonly auth = inject(AuthService);

  private readonly ids$ = new BehaviorSubject<string[]>([]);
  private loadedForToken: string | null = null;
  private loadingForToken: string | null = null;

  /** Набор залайканных id текущего пользователя. */
  readonly ids = this.ids$.asObservable();

  constructor() {
    this.auth.user.subscribe(() => this.load());
    this.load();
  }

  /** Загрузить лайки при старте и после входа/выхода. */
  private load(): void {
    const token = this.tokens.get();
    if (!token) {
      this.loadedForToken = null;
      this.loadingForToken = null;
      this.ids$.next([]);
      return;
    }
    if (this.loadedForToken === token || this.loadingForToken === token) return;
    this.loadingForToken = token;
    this.http.get<{ ids: string[] }>('/api/favorites').pipe(apiErrors()).subscribe({
      next: ({ ids }) => {
        if (this.tokens.get() !== token) return;
        this.loadingForToken = null;
        this.loadedForToken = token;
        this.ids$.next(Array.isArray(ids) ? ids : []);
      },
      error: () => {
        if (this.loadingForToken === token) this.loadingForToken = null;
        if (this.tokens.get() === token) this.ids$.next([]);
      },
    });
  }

  /** Реактивно: залайкан ли тайтл. */
  isFavorite(id: string): Observable<boolean> {
    return this.ids$.pipe(map((ids) => ids.includes(id)));
  }

  /** Переключить лайк. Возвращает новое состояние (true — теперь лайк). */
  toggle(id: string): Observable<boolean> {
    if (!this.tokens.get()) {
      this.router.navigate(['/auth']);
      return of(false);
    }
    const current = this.ids$.getValue();
    const wasLiked = current.includes(id);
    // Оптимистично обновляем UI, сервер подтвердит.
    this.ids$.next(wasLiked ? current.filter((x) => x !== id) : [...current, id]);

    return this.http
      .post<{ liked: boolean }>(`/api/titles/${id}/like`, {})
      .pipe(
        apiErrors(),
        map((res) => {
          // Согласуем локальное состояние с ответом сервера без дублей.
          const next = new Set(this.ids$.getValue());
          if (res.liked) next.add(id);
          else next.delete(id);
          this.loadedForToken = this.tokens.get();
          this.ids$.next([...next]);
          return res.liked;
        }),
        catchError(() => {
          // Запрос не прошёл — откатываем оптимистичное изменение.
          const next = new Set(this.ids$.getValue());
          if (wasLiked) next.add(id);
          else next.delete(id);
          this.ids$.next([...next]);
          return of(wasLiked);
        }),
      );
  }
}