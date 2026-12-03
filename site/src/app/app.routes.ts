import { Routes } from '@angular/router';
import { adminGuard, authedGuard } from './guards/route-guards';

/**
 * Маршруты приложения.
 *
 * Каждая страница — отдельный чанк (`loadComponent`), поэтому стартовый бандл
 * содержит только каркас. PreloadAllModules (app.config.ts) догружает остальные
 * чанки в простое, так что клиентские переходы всё равно мгновенные.
 */
export const routes: Routes = [
  {
    path: '',
    loadComponent: () => import('./pages/catalog/catalog').then((m) => m.CatalogComponent),
  },
  {
    path: 'category/:id',
    loadComponent: () => import('./pages/category/category').then((m) => m.CategoryComponent),
  },
  {
    path: 'genre/:id',
    loadComponent: () => import('./pages/genre/genre').then((m) => m.GenreComponent),
  },
  {
    path: 'search',
    loadComponent: () => import('./pages/search/search').then((m) => m.SearchComponent),
  },
  {
    path: 'title/:id',
    loadComponent: () => import('./pages/title-detail/title-detail').then((m) => m.TitleDetailComponent),
  },
  {
    path: 'favorites',
    canActivate: [authedGuard],
    loadComponent: () => import('./pages/favorites/favorites').then((m) => m.FavoritesComponent),
  },
  {
    path: 'downloads',
    canActivate: [authedGuard],
    loadComponent: () => import('./pages/downloads/downloads').then((m) => m.DownloadsComponent),
  },
  {
    // «Недавние» — только лента действий; загрузки живут на /downloads.
    path: 'activity',
    canActivate: [authedGuard],
    loadComponent: () => import('./pages/activity/activity').then((m) => m.ActivityComponent),
  },
  {
    // Страница просмотра: серия живёт в ?episode=N, поэтому перезагрузка
    // возвращает в тот же эпизод, а уход — на «Недавние», а не обратно в плеер.
    path: 'watch/:id',
    canActivate: [authedGuard],
    loadComponent: () => import('./pages/watch/watch').then((m) => m.WatchComponent),
  },
  {
    // Админка: дашборд, история заказов и пользователи — отдельными страницами.
    // Гость и обычный пользователь видят 404: панель не подтверждает себя.
    path: 'admin',
    canActivate: [adminGuard],
    loadComponent: () => import('./pages/admin/admin').then((m) => m.AdminComponent),
  },
  {
    path: 'admin/orders',
    canActivate: [adminGuard],
    loadComponent: () => import('./pages/admin/orders').then((m) => m.AdminOrdersComponent),
  },
  {
    path: 'admin/users',
    canActivate: [adminGuard],
    loadComponent: () => import('./pages/admin/users').then((m) => m.AdminUsersComponent),
  },
  {
    path: 'auth',
    loadComponent: () => import('./pages/auth/auth').then((m) => m.AuthComponent),
  },
  {
    // Адрес для тех, кому закрытая страница не положена: и guard, и `**`.
    path: '404',
    loadComponent: () => import('./pages/not-found/not-found').then((m) => m.NotFoundComponent),
  },
  {
    path: '**',
    loadComponent: () => import('./pages/not-found/not-found').then((m) => m.NotFoundComponent),
  },
];
