import { ApplicationConfig, provideBrowserGlobalErrorListeners } from '@angular/core';
import { provideRouter, withPreloading, PreloadAllModules } from '@angular/router';
import { provideHttpClient, withFetch, withInterceptors } from '@angular/common/http';
import { routes } from './app.routes';
import { authInterceptor } from './services/auth.interceptor';
import { ssrCookieInterceptor } from './services/ssr-cookie.interceptor';
import { ssrApiOriginInterceptor } from './services/ssr-api-origin.interceptor';
import { provideClientHydration, withHttpTransferCacheOptions } from '@angular/platform-browser';

export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    // Маршруты ленивые: PreloadAllModules догружает чанки в простое, чтобы
    // клиентская навигация после SSR-гидратации была мгновенной.
    provideRouter(routes, withPreloading(PreloadAllModules)),
    // withFetch нужен для серверного рендера. Относительные /api/… на сервере
    // Angular разрешает против адреса входящего запроса, поэтому URL одинаковый
    // в браузере и на сервере — иначе не сработает кеш ответов ниже.
    provideHttpClient(withFetch(), withInterceptors([ssrApiOriginInterceptor, ssrCookieInterceptor, authInterceptor])),
    // Кеш HTTP-ответов серверного рендера: после гидратации браузер не повторяет
    // те же GET-запросы, а берёт данные из переданного состояния.
    // /api/* из кеша исключён: серверный рендер анонимный, и закешированный
    // 401 от /api/auth/me после гидратации «выкидывал» вошедшего пользователя
    // на /auth (в том числе при обновлении страницы просмотра).
    provideClientHydration(
      withHttpTransferCacheOptions({
        includePostRequests: false,
        filter: (req) => !req.url.includes('/api/'),
      }),
    ),
  ],
};
