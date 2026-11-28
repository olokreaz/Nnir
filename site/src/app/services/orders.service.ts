import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Router } from '@angular/router';
import { Observable, catchError, map, of, Subject } from 'rxjs';
import { apiErrors } from './auth.service';
import { TokenStore } from './token-store';
import { TorrentResult } from '../models/title';

/** Заказ на скачивание («Заказать»): статуc и поток жизни к плееру. */
export interface Order {
  id: string;
  titleId: string;
  episode: number;
  source: string;
  magnet: string;
  title: string;
  status: 'queued' | 'downloading' | 'ready' | 'error';
  progress: number;
  filePath: string;
  fileSize: number;
  preview: string;
  error: string;
  createdAt: string;
}

/**
 * Очередь заказов (ПР3+): «Заказать» ставит тайтл в очередь, сервер качает
 * торрент через aria2 → status 'ready' → файл доступен через /api/stream.
 *   POST   /api/orders            → {order}
 *   GET    /api/orders            → Order[]
 *   DELETE /api/orders/{id}       → отменить
 *   GET    /api/stream/{id}       → видео (Range), /api/stream/{id}/preview
 * Гость: заказ недоступен — мягко уводим на /auth.
 */
@Injectable({ providedIn: 'root' })
export class OrdersService {
  private readonly http = inject(HttpClient);
  private readonly tokens = inject(TokenStore);
  private readonly router = inject(Router);

  private readonly changed = new Subject<void>();
  /** Событие при изменении списка заказов (для опроса в «Мои загрузки»). */
  readonly onChanged = this.changed.asObservable();

  list(): Observable<Order[]> {
    if (!this.tokens.get()) {
      this.router.navigate(['/auth']);
      return of([]);
    }
    return this.http.get<Order[]>('/api/orders').pipe(apiErrors());
  }

  /** Поставить тайтл в очередь. Магнет-источник сервер берёт из трекерного поиска. */
  order(titleId: string, episode = 1): Observable<Order | null> {
    if (!this.tokens.get()) {
      this.router.navigate(['/auth']);
      return of(null);
    }
    return this.http
      .post<{ order: Order }>('/api/orders', { titleId, episode })
      .pipe(
        apiErrors(),
        map((res) => {
          this.changed.next();
          return res.order;
        }),
        catchError(() => of(null)),
      );
  }

  cancel(id: string): Observable<boolean> {
    if (!this.tokens.get()) return of(false);
    return this.http.delete<{ deleted: boolean }>(`/api/orders/${id}`).pipe(
      apiErrors(),
      map((r) => {
        this.changed.next();
        return r.deleted;
      }),
      catchError(() => of(false)),
    );
  }

  /** Полный URL видео-файла заказа (для <video src> или карточки плеера). */
  streamUrl(id: string): string {
    return `/api/stream/${id}`;
  }

  previewUrl(id: string): string | null {
    const o = this.memo.get(id);
    return o && o.preview ? `/api/stream/${id}/preview` : null;
  }

  /** Простой кэш заказов для подписей превью (без перезапроса). */
  private readonly memo = new Map<string, Order>();
  remember(o: Order): void {
    this.memo.set(o.id, o);
  }

  bestWebUrl(r: TorrentResult): string | null {
    return r.url || null;
  }
}