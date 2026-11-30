import { isPlatformBrowser } from '@angular/common';
import { HttpInterceptorFn } from '@angular/common/http';
import { inject, PLATFORM_ID, REQUEST } from '@angular/core';

/**
 * SSR: пробрасывает cookie входящего запроса в вызовы API.
 *
 * Сессия живёт в HttpOnly-cookie, которую JS прочитать не может, но серверный
 * рендер — может: он получает заголовок Cookie в исходном запросе. Без этого
 * первый HTML всегда был бы «гостем», и после перезагрузки шапка мигала бы
 * с «Войти» на имя пользователя.
 */
export const ssrCookieInterceptor: HttpInterceptorFn = (req, next) => {
  if (isPlatformBrowser(inject(PLATFORM_ID))) {
    return next(req); // В браузере cookie уходят сами, вмешиваться не нужно.
  }
  const incoming = inject(REQUEST, { optional: true });
  const cookie = incoming?.headers.get('cookie');
  if (!cookie || !req.url.includes('/api/')) {
    return next(req);
  }
  return next(req.clone({ setHeaders: { cookie } }));
};
