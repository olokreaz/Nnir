# 05. Фронтенд: Angular 22 + SSR

`site/` — Angular-приложение с серверным рендером. Один билд даёт два бандла:
браузерный (`dist/site/browser`) и серверный (`dist/site/server/server.mjs`),
который запускается на Node 22 и рендерит HTML на каждый запрос.

- Framework: Angular 22.3, standalone-компоненты, signals, `@if/@for/@defer`.
- Стили: Tailwind CSS 4 (PostCSS), плюс собственный `src/styles.css`.
- Плеер: VidStack 1.15 + hls.js 1.7.
- Сборщик: `@angular/build:application`, SSR entry `src/server.ts`.

## 1. Где что лежит

```
site/src/
├── main.ts                  bootstrap браузера
├── main.server.ts           bootstrap сервера
├── server.ts                Express: SSR + прокси /api, /posters, 404 для /img,/fonts
├── styles.css               глобальные стили, фоны, утилиты
├── app/
│   ├── app.ts / app.html    шапка, поиск, меню, мобильное меню, фон-мозаика
│   ├── app.routes.ts        маршруты и lazy loadComponent
│   ├── app.routes.server.ts режим рендера по маршрутам
│   ├── app.config.ts        провайдеры: router, http, hydration
│   ├── app.config.server.ts серверные провайдеры
│   ├── guards/              authedGuard, adminGuard
│   ├── models/              Title, TorrentResult, User, Comment, Order
│   ├── services/            HTTP + состояние
│   ├── components/          title-card, title-row, marquee-row, watch-row, video-player
│   └── pages/               catalog, category, genre, search, title-detail,
│                            favorites, downloads, activity, watch, admin/*,
│                            auth, not-found
└── public/
    ├── img/                 постеры, кадры, фоны (локально)
    ├── fonts/ + fonts.css   Inter локально (сборка не зависит от интернета)
    └── catalog.json         снимок каталога для прототипа ПР2
```

## 2. Маршруты и режим рендера

| URL | Компонент | Режим | Guard |
|---|---|---|---|
| `/` | CatalogComponent | Server | — |
| `/category/:id` | CategoryComponent | Server | — |
| `/genre/:id` | GenreComponent | Server | — |
| `/search` | SearchComponent | Server | — |
| `/title/:id` | TitleDetailComponent | Server | — |
| `/favorites` | FavoritesComponent | Client | `authedGuard` |
| `/downloads` | DownloadsComponent | Client | `authedGuard` |
| `/activity` | ActivityComponent | Client | `authedGuard` |
| `/watch/:id?episode=N` | WatchComponent | Client | `authedGuard` |
| `/admin` | AdminComponent | Client | `adminGuard` |
| `/admin/orders` | AdminOrdersComponent | Client | `adminGuard` |
| `/admin/users` | AdminUsersComponent | Client | `adminGuard` |
| `/auth` | AuthComponent | Client | — |
| `/**` | NotFoundComponent | Server | — |

Каждая страница — отдельный чанк (`loadComponent`), `PreloadAllModules`
догружает остальные в простое. `admin*` для чужих — не форма входа, а `/404`:
панель не подтверждает своё существование (API отвечает так же).

`app.routes.server.ts` задаёт `RenderMode.Server` для публичных страниц и
`RenderMode.Client` для зависящих от сессии. Это не «SSR или SPA», а гибрид:
первый кадр рисует сервер, дальше навигацией занимается Angular Router без
перезагрузки.

## 3. SSR-конвейер

```
GET /
  → nginx → web:4000
  → server.ts: express
      /api, /posters → прокси на NNIR_API_BASE
      express.static(browser)
      остальное → AngularNodeAppEngine.handle(req)
  → Angular SSR: провайдеры + рендер маршрута
      HttpClient GET /api/... (относительный)
        → ssrApiOriginInterceptor: origin = NNIR_API_BASE
        → ssrCookieInterceptor: Cookie входящего запроса
        → authInterceptor: Bearer из TokenStore (на сервере пусто)
  → HTML + <script id="ng-state"> (transfer cache)
  → браузер: hydrate, дальше клиентские переходы
```

### Провайдеры (`app.config.ts`)

- `provideRouter(routes, withPreloading(PreloadAllModules))`.
- `provideHttpClient(withFetch(), withInterceptors([...]))` — порядок важен:
  сначала подмена origin, затем cookie, затем Bearer.
- `provideClientHydration(withHttpTransferCacheOptions({ filter: (req) =>
  !req.url.includes('/api/') }))` — кеш GET-ответов сервера, но **без `/api/*`**:
  серверный рендер анонимный, и закешированный 401 от `/api/auth/me` после
  гидратации «выкидывал» вошедшего пользователя на `/auth`, в том числе при
  обновлении страницы просмотра.

### SSR-перехватчики

| Файл | Что делает | Зачем |
|---|---|---|
| `ssr-api-origin.interceptor.ts` | на сервере заменяет origin относительного `/api/...` на `NNIR_API_BASE` | внутри контейнера адрес `http://<host>:8080` недоступен → ECONNREFUSED и «пустой» HTML |
| `ssr-cookie.interceptor.ts` | копирует `Cookie` входящего запроса в серверные вызовы | шапка сразу знает пользователя, нет мигания «Войти» |
| `auth.interceptor.ts` | добавляет `Authorization: Bearer` из `TokenStore` | совместимость с токеном в localStorage |

`browser-globals.ts` закрывает браузерные API: на сервере не читается
`localStorage`, не создаются подписки на `window`/`document`.

## 4. Сервисы

| Сервис | Ответственность | Ручки |
|---|---|---|
| `CatalogService` | каталог, жанры, поиск, автообновление | `GET /api/titles`, `/api/genres`, `/api/search`, `/api/titles/{id}` |
| `AuthService` | сессия, вход/регистрация/выход, `whenReady()` | `/api/auth/*` |
| `TokenStore` | токен (localStorage, JSON-обёртка) | — |
| `FavoritesService` | избранное и лайки | `GET /api/favorites`, `POST /api/titles/{id}/like` |
| `OrdersService` | заказы, админ-список, ручные заказы | `/api/orders`, `/api/admin/orders*` |
| `CommentsService` | комментарии | `/api/comments` |
| `WatchHistoryService` | прогресс просмотра | `/api/watch` |
| `ActivityService` | лента | `/api/activity` |
| `AdminService` | статистика, история, экспорт, пользователи | `/api/admin/*` |

Особенности `CatalogService`:

- каталог грузится один раз, живёт в `BehaviorSubject`;
- автообновление: `interval(30_000)` + `fromEvent(window, 'focus')`, только в
  браузере (`isBrowserRuntime`);
- новые id, появившиеся при обновлении, показываются бейджем «новое»;
- «Новинки» — тайтлы за последние 7 дней, «Выбор редакции» — `featured`;
- жанры приходят из `/api/genres`, а не считаются на клиенте.

## 5. Компоненты

| Компонент | Назначение |
|---|---|
| `title-card` | постер + лайк + переход на детальную; используется в сетках и лентах |
| `title-row` | горизонтальная рельса карточек |
| `marquee-row` | бегущая лента «Новинки» (две копии для бесшовной прокрутки) |
| `watch-row` | карточка «продолжить просмотр» с прогрессом |
| `video-player` | обёртка VidStack: HLS, главы, меню озвучки |

### Плеер (`video-player`)

- VidStack импортируется **в компоненте**, а не в `main.ts`: ~233 КБ JS
  попадают в ленивый чанк и грузятся только при открытии видео.
- Стили плеера собираются из `node_modules/vidstack/player/styles/*.css` в общий
  `styles-*.css` (`angular.json`), CDN не используется.
- Главы — `<track kind="chapters">` (WebVTT): VidStack сам режет таймлайн на
  секции. `@for` по URL, а не `@if`, чтобы смена серии пересоздавала `<track>`.
- Мультиозвучка: если `mediaInfo.episodes[N].audio` содержит больше одной
  дорожки, под плеером появляется меню «Озвучка»; переключение — через
  `hls.audioTrack`, выбор запоминается в `localStorage`.
- `Escape` возвращает в загрузки; позиция сохраняется на `timeupdate` (троттлинг)
  и на `pagehide`.

## 6. Страницы

| Страница | Что показывает |
|---|---|
| `/` каталог | hero, «Новинки» (marquee), «Продолжить просмотр», «Смотреть сейчас», избранное, рекомендации, жанровые ленты |
| `/category/:id` | категория (`classic/rus/anime/series`), сортировки и фильтры |
| `/genre/:id` | тайтлы жанра |
| `/search` | результаты поиска (каталог + внешние), форма работает и на iPhone (`submit`, а не `keyup.enter`) |
| `/title/:id` | описание, рейтинги, актёры, награды, кадры (`@defer on idle`), похожие, «где скачать», комментарии, лайк |
| `/favorites` | избранное (только после входа) |
| `/downloads` | заказы: «Качается», «Готово к просмотру», «Не удалось»; прогресс, отмена |
| `/activity` | лента по дням: «Сегодня», «Вчера», дата |
| `/watch/:id` | плеер, серия из `?episode=`, рельса серий, главы, озвучки |
| `/admin` | дашборд, графики динамики (24 ч / 7 дн / 30 дн), срез, экспорт |
| `/admin/orders` | все заказы, модерация, удаление, webcopy, ручной заказ |
| `/admin/users` | поиск, фильтры, выдача админа, бан |
| `/auth` | вход и регистрация с кодом подтверждения |
| `/404` | «не найдено» (в т. ч. для закрытых страниц) |

Детальная страница использует `@defer (on idle)` для «Кадров» и «Похожего»:
после SSR-гидратации `IntersectionObserver` для `on viewport` не срабатывает
(плейсхолдер уже в разметке сервера), блок остался бы пустым.

## 7. Стили и ассеты

- Tailwind 4 через PostCSS (`.postcssrc.json`), утилиты в шаблонах, тёмная
  тема по умолчанию.
- `styles.css` — глобальные переменные, фон-мозаика постеров, скроллбары,
  анимации marquee.
- Шрифт Inter — локально в `public/fonts` + `fonts.css`; `font/woff2` сжимается
  nginx. Внешних запросов нет.
- Постеры и кадры — `public/img` и `/posters/...` из data. `server.ts` отдаёт
  честный 404 на отсутствующий `/img` и `/fonts`, иначе браузер получал бы HTML
  вместо картинки.

## 8. Сборка и бюджеты

```bash
cd site
npm ci
npx ng build              # production по умолчанию
node dist/site/server/server.mjs
```

`angular.json`:

- `outputMode: "server"` (browser + server);
- `security.allowedHosts: ["*"]` — стенд открывается по любому IP; в проде
  перечисляют конкретные хосты, иначе SSR отвечает 400 на незнакомый `Host`;
- бюджеты: стартовый бандл 500 КБ warning / 1 МБ error, стили компонента
  4/8 КБ;
- `outputHashing: "all"`.

Фактические размеры (из README): стартовый JS 453 КБ (109 КБ gzip), страница
`/title/kuhnya` 89 КБ → 22,8 КБ gzip.

## 9. Грабли SSR (проверено на этом проекте)

1. **`Host` без порта.** Angular на сервере строит абсолютный адрес из заголовка
   `Host`; nginx должен передавать `$http_host`, а не `$host`. Иначе SSR ходит на
   `http://10.0.0.10/api/...` (порт 80) и страницы приезжают пустыми при 200.
2. **`on viewport` после гидратации не срабатывает** — использовать `on idle`.
3. **Transfer cache и `/api`.** Кешировать ответы API нельзя: анонимный 401
   ломает вход после гидратации. Фильтр исключает `/api/*`.
4. **`NNIR_API_BASE`.** В compose это `http://nginx`, а не `http://api:8000`:
   серверный рендер должен видеть ту же маршрутизацию, что браузер (иначе
   сервер увидит один API, а клиент другой).
5. **`localStorage` на сервере.** Только через `browser-globals`/`TokenStore`;
   прямой доступ валит SSR.
6. **Смена серии.** `<track>` пересоздаётся через `@for` по URL, иначе главы
   остаются от прошлой серии.
7. **Пустые картинки.** `/img` и `/fonts` без файла → 404 от Express, а не
   отрендеренная страница.

## 10. Легаси-прототип

`../sites/` и `../assets/` — статический прототип ПР1 (HTML/CSS/постеры).
Он не участвует в сборке и оставлен как история. `site/public/catalog.json` —
снимок каталога для ПР2, когда API ещё не было.
