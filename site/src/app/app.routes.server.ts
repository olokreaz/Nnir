import { RenderMode, ServerRoute } from '@angular/ssr';

/**
 * Режим рендера по маршрутам — гибрид SSR/SPA:
 *
 * - каталог, категории, жанры, поиск и детальные — Server: им нужен HTML для
 *   быстрого первого кадра и поисковиков;
 * - личные страницы (/favorites, /downloads, /activity, /watch, /admin, /auth) —
 *   Client: данные зависят от cookie-сессии, серверный HTML всё равно пустой,
 *   поэтому не тратим серверное время и отдаём оболочку, которую рисует браузер;
 * - всё остальное — Server (404 и прочее).
 *
 * После гидратации навигация клиентская: Angular Router не перезагружает
 * страницу, чанки маршрутов предзагружаются в простое (PreloadAllModules).
 */
export const serverRoutes: ServerRoute[] = [
  { path: '', renderMode: RenderMode.Server },
  { path: 'category/:id', renderMode: RenderMode.Server },
  { path: 'genre/:id', renderMode: RenderMode.Server },
  { path: 'search', renderMode: RenderMode.Server },
  { path: 'title/:id', renderMode: RenderMode.Server },
  { path: 'favorites', renderMode: RenderMode.Client },
  { path: 'downloads', renderMode: RenderMode.Client },
  { path: 'activity', renderMode: RenderMode.Client },
  { path: 'watch/:id', renderMode: RenderMode.Client },
  { path: 'admin', renderMode: RenderMode.Client },
  { path: 'admin/orders', renderMode: RenderMode.Client },
  { path: 'admin/users', renderMode: RenderMode.Client },
  { path: 'auth', renderMode: RenderMode.Client },
  { path: '**', renderMode: RenderMode.Server },
];
