import { RenderMode, ServerRoute } from '@angular/ssr';

/**
 * Режим рендера маршрутов.
 *
 * Server (SSR), а не Prerender: каталог, жанры и детальные страницы берут данные
 * из БД, поэтому HTML собирается на каждый запрос, а не один раз при сборке.
 * /downloads и /admin зависят от пользователя — они тоже рендерятся на сервере,
 * но данные догружает браузер после гидратации (токен лежит в localStorage).
 */
export const serverRoutes: ServerRoute[] = [
  {
    path: '**',
    renderMode: RenderMode.Server,
  },
];
