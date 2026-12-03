import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';
import { map } from 'rxjs';
import { AuthService } from '../services/auth.service';

/**
 * Личные страницы (/favorites, /downloads, /activity, /watch): гостя просим
 * войти и после входа возвращаем туда, куда он шёл.
 *
 * Сессия может жить в HttpOnly-cookie, поэтому ответ даёт только /api/auth/me —
 * его и ждём через whenReady(), одного запроса на всё приложение.
 */
export const authedGuard: CanActivateFn = (_route, state) => {
  const auth = inject(AuthService);
  const router = inject(Router);
  return auth
    .whenReady()
    .pipe(map((user) => (user ? true : router.parseUrl(`/auth?next=${encodeURIComponent(state.url)}`))));
};

/**
 * Админка: чужим показываем 404, а не форму входа.
 *
 * Так панель не подтверждает своё существование ни в URL, ни в API: бэкенд на
 * /api/admin/* тоже отвечает 404. Аноним и обычный пользователь видят одну и ту
 * же страницу «не найдено», а ссылка «Панель админа» в шапке есть только у админа.
 */
export const adminGuard: CanActivateFn = () => {
  const auth = inject(AuthService);
  const router = inject(Router);
  return auth.whenReady().pipe(map((user) => (user?.isAdmin ? true : router.parseUrl('/404'))));
};
