import { isPlatformBrowser } from '@angular/common';
import { HttpInterceptorFn } from '@angular/common/http';
import { inject, PLATFORM_ID, REQUEST } from '@angular/core';

/**
 * SSR: адрес API берётся из NNIR_API_BASE, а не из URL входящего запроса.
 *
 * Angular на сервере разрешает относительные `/api/...` против адреса запроса,
 * то есть против `http://<host>:8080`. Внутри контейнера сайта такого адреса
 * нет — и серверный рендер падал с ECONNREFUSED, отдавая «пустой» HTML (данные
 * потом догружал браузер). Здесь переписываем origin на сервисное имя nginx.
 *
 * В браузере ничего не меняем: там `/api/...` идут на тот же origin, что и
 * страница, и проксирует их nginx.
 */
export const ssrApiOriginInterceptor: HttpInterceptorFn = (req, next) => {
  if (isPlatformBrowser(inject(PLATFORM_ID))) return next(req);

  const base = serverApiBase();
  if (!base || !req.url.includes('/api/')) return next(req);

  const incoming = inject(REQUEST, { optional: true });
  let url: URL;
  try {
    url = new URL(req.url, incoming?.url ?? base);
  } catch {
    return next(req);
  }
  const baseUrl = new URL(base);
  if (url.host === baseUrl.host) return next(req);

  return next(
    req.clone({
      url: `${baseUrl.origin}${url.pathname}${url.search}`,
    }),
  );
};

/** Адрес API из окружения Node (в браузере process нет). */
function serverApiBase(): string | null {
  const env = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env;
  const value = env?.['NNIR_API_BASE'];
  return value && /^https?:\/\//.test(value) ? value.replace(/\/+$/, '') : null;
}
