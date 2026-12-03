import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Router } from '@angular/router';
import { Observable, catchError, map, of, Subject, switchMap } from 'rxjs';
import { AuthService, apiErrors } from './auth.service';
import { TokenStore } from './token-store';
import { TorrentResult } from '../models/title';

/** Заказ на скачивание («Заказать»): статуc и поток жизни к плееру. */
export interface Order {
  id: string;
  titleId: string;
  episode: number;
  source: string;
  title: string;
  status: 'queued' | 'downloading' | 'ready' | 'error' | 'pending_approval' | 'rejected';
  progress: number;
  filePath: string;
  fileSize: number;
  preview: string;
  error: string;
  createdAt: string;
  /** Аналоги (другие magnet той же раздачи) — видны админу в панели. */
  alternatives?: TorrentAlt[];
  /** Видеофайлы торрента (= серии): [{name, size, season, episode, label}]. */
  files?: { name: string; size: number; season?: number; episode?: number; label?: string }[];
  /** Текущая серия в плеере (для сериалов). */
  curEpisode?: number;
  /** Что data уже собрала: { episodes: { "1": { hls, webcopy, audio } } }. */
  mediaInfo?: {
    episodes?: Record<string, { hls?: string; webcopy?: string; audio?: AudioTrackInfo[] }>;
  };
}

/**
 * Аудиодорожка файла (озвучка). Index — порядок среди звуковых потоков;
 * в HLS-мастере дорожки идут в том же порядке, поэтому по нему и сопоставляем.
 */
export interface AudioTrackInfo {
  index: number;
  stream?: number;
  codec?: string;
  channels?: number;
  language?: string;
  title?: string;
  default?: boolean;
}

/** Одна альтернативная раздача (magnet) из трекерного поиска. */
export interface TorrentAlt {
  tracker: string;
  trackerName: string;
  title: string;
  size: string;
  seeds: number;
  magnet: string;
}

/** Заказ в админ-панели: + автор + magnet (текущий исполнитель) + файлы/размер. */
export interface AdminOrder extends Order {
  userName?: string;
  userEmail?: string;
  magnet?: string;
  /** Заявленный размер раздачи (из трекера). */
  torrentSize?: number;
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
  private readonly auth = inject(AuthService);
  private readonly router = inject(Router);

  private readonly changed = new Subject<void>();
  /** Событие при изменении списка заказов (для опроса в «Мои загрузки»). */
  readonly onChanged = this.changed.asObservable();

  list(): Observable<Order[]> {
    // Сессия может жить в HttpOnly-cookie — её не видно из JS, поэтому ждём
    // ответ /api/auth/me, а не гадаем по localStorage.
    return this.auth.whenReady().pipe(
      switchMap((u) => {
        if (!u) {
          // Никаких редиректов: заказы нужны и на публичной главной (ленты
          // «продолжить просмотр» / «смотреть сейчас»). Страницы, которым
          // нужен вход, показывают своё приглашение сами.
          return of([]);
        }
        return this.http.get<Order[]>('/api/orders').pipe(apiErrors());
      }),
    );
  }

  /** Поставить тайтл в очередь. Без magnet — сервер выберет лучшую раздачу;
   * с magnet — пользователь выбрал конкретную раздачу, всегда ждёт одобрения. */
  order(titleId: string, episode = 1, magnet = ''): Observable<Order | null> {
    return this.auth.whenReady().pipe(
      switchMap((u) => {
        if (!u) {
          this.router.navigate(['/auth']);
          return of(null);
        }
        return this.http
          .post<{ order: Order }>('/api/orders', { titleId, episode, magnet })
          .pipe(
            apiErrors(),
            map((res) => {
              this.changed.next();
              return res.order;
            }),
            catchError(() => of(null)),
          );
      }),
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

  /** Полный URL видео-файла заказа (для <video src> — Range стримит сам браузер).
   *  В <video src> нельзя приложить Bearer-заголовок — токен идёт query-параметром.
   *  Суффикс .mp4 нужен плееру VidStack: он определяет тип медиа по расширению URL. */
  streamUrl(id: string): string {
    const t = this.tokens.get();
    return t ? `/api/stream/${id}.mp4?token=${encodeURIComponent(t)}` : `/api/stream/${id}.mp4`;
  }

  // -------- Панель админа --------

  /** Все заказы (только для админа). */
  adminAll(): Observable<AdminOrder[]> {
    if (!this.tokens.get()) return of([]);
    return this.http.get<AdminOrder[]>('/api/admin/orders').pipe(apiErrors());
  }

  /** Одобрить тяжёлый заказ; magnet — опционально выбранный аналог. */
  approve(id: string, magnet = ''): Observable<boolean> {
    return this.http
      .post<{ started: boolean }>(`/api/admin/orders/${id}/approve`, { magnet })
      .pipe(apiErrors(), map(() => true), catchError(() => of(false)));
  }

  /** Отклонить тяжёлый заказ. */
  reject(id: string): Observable<boolean> {
    return this.http
      .post<{ rejected: boolean }>(`/api/admin/orders/${id}/reject`, {})
      .pipe(apiErrors(), map(() => true), catchError(() => of(false)));
  }

  /** [Админ] Загрузить свой архив на тайтл (.zip с видео). Готов сразу. */
  adminUpload(titleId: string, file: File): Observable<Order | null> {
    if (!this.tokens.get()) return of(null);
    const fd = new FormData();
    fd.append('archive', file);
    return this.http
      .post<{ order: Order }>(`/api/admin/upload?title_id=${encodeURIComponent(titleId)}`, fd)
      .pipe(
        apiErrors(),
        map((res) => {
          this.changed.next();
          return res.order;
        }),
        catchError(() => of(null)),
      );
  }

  /** Админ: удалить заказ полностью (БД + файлы с диска). */
  adminDelete(id: string): Observable<boolean> {
    return this.http
      .delete<{ deleted: boolean }>(`/api/admin/orders/${id}`)
      .pipe(apiErrors(), map(() => true), catchError(() => of(false)));
  }

  /** Заказ по id: из кэша, иначе из списка — для страницы просмотра. */
  byId(id: string): Observable<Order | null> {
    const cached = this.memo.get(id);
    if (cached) return of(cached);
    return this.list().pipe(
      map((list) => {
        const found = list.find((o) => o.id === id) ?? null;
        if (found) this.memo.set(found.id, found);
        return found;
      }),
      catchError(() => of(null)),
    );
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