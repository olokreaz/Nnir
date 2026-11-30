import { ApplicationConfig, provideBrowserGlobalErrorListeners } from '@angular/core';
import { provideRouter } from '@angular/router';
import { provideHttpClient, withFetch, withInterceptors } from '@angular/common/http';
import { routes } from './app.routes';
import { authInterceptor } from './services/auth.interceptor';
import { ssrCookieInterceptor } from './services/ssr-cookie.interceptor';
import { provideClientHydration, withHttpTransferCacheOptions } from '@angular/platform-browser';

export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    provideRouter(routes),
    // withFetch нужен для серверного рендера. Относительные /api/… на сервере
    // Angular разрешает против адреса входящего запроса, поэтому URL одинаковый
    // в браузере и на сервере — иначе не сработает кеш ответов ниже.
    provideHttpClient(withFetch(), withInterceptors([ssrCookieInterceptor, authInterceptor])),
    // Кеш HTTP-ответов серверного рендера: после гидратации браузер не повторяет
    // те же GET-запросы, а берёт данные из переданного состояния.
    provideClientHydration(withHttpTransferCacheOptions({ includePostRequests: false })),
  ],
};
