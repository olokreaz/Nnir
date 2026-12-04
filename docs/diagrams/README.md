# Интерактивные карты NNIR

Пять самостоятельных HTML-файлов, собранных Archify: тёмная/светлая тема,
живая анимация, клик по узлу открывает карточку с деталями, есть поиск и
экспорт. Открываются прямо из файловой системы (интернет не нужен):

```bash
xdg-open docs/diagrams/architecture-overview.html
# или, если браузер не открывает file://
python3 -m http.server 8090 --directory docs/diagrams
# → http://localhost:8090/architecture-overview.html
```

## Что где

| Файл | Тип | О чём |
|---|---|---|
| [architecture-overview.html](architecture-overview.html) | architecture | Компоненты и границы: браузер → nginx → web/api/data, Postgres (две логические БД), Redis, aria2c, ffmpeg, `/srv/media`, `/srv/streams`, внешние источники |
| [order-sequence.html](order-sequence.html) | sequence | Путь заказа: клик «Скачать» → поиск раздачи → запись в core + задача в data → aria2 → ffmpeg-работы → `/api/orders` → плеер |
| [database-erd.html](database-erd.html) | ERD | 19 таблиц и 195 физических колонок двух баз: `nnir_core` (13) и `nnir_media` (6), семь доменов, PK/FK/UNIQUE |
| [enrichment-dataflow.html](enrichment-dataflow.html) | dataflow | Ночное наполнение и обогащение: TMDB/КП/OMDB/Shikimori/Wikidata → дедуп → постеры на диск → `titles` → API → SSR |
| [download-lifecycle.html](download-lifecycle.html) | lifecycle | Статусы заказа и медиа-задачи: `pending_approval → queued → downloading → ready`, ветки `error/rejected/cancelled`, очередь `preview/webcopy/hls` |

Карты дополняют текст, а не заменяют его: факты и оговорки — в
[01-architecture.md](../01-architecture.md), [03-data-service.md](../03-data-service.md),
[04-database.md](../04-database.md), [06-api.md](../06-api.md).

## Как читать

- **architecture**: сплошные рамки — границы (браузер, docker-хост, внешняя
  сеть); внутри — контейнеры и их порты. Подписи на связях — протокол и способ
  аутентификации (`X-Data-Token`, cookie/Bearer, SQL).
- **sequence**: порядок сообщений сверху вниз; пунктир — ответ; блоки
  `alt/loop` показывают ветки (кеш, одобрение, опрос).
- **ERD**: каждая таблица — все физические колонки с SQL-типом; ключи помечены
  `pk/fk/uk`; цветные полосы — домены. Связь `orders.id ↔ download_tasks.id`
  нарисована примечанием, а не ребром: внешнего ключа между базами нет.
- **dataflow**: прямоугольники — этапы, цилиндры — хранилища, крайние узлы —
  источники и потребители. Поток идёт слева направо.
- **lifecycle**: круги — состояния, стрелки — переходы с условием; терминальные
  состояния выделены.

## Оговорки к картам

- В `architecture` процессы `aria2c` и `ffmpeg` показаны отдельными узлами,
  хотя живут внутри контейнера `data` — так видно, кто именно работает с
  файлами.
- В `sequence` Postgres core и media объединены в одну дорожку, а кеш Redis
  показан карточкой; опрос `GET /api/orders` + `/internal/tasks` и ветка
  одобрения админом не развёрнуты стрелками, чтобы не утонуть в деталях.
- В `database-erd` показаны рабочие таблицы `nnir_media`; исторические копии
  `artifacts` и `torrent_peek_cache` в `nnir_core` упомянуты карточкой. У
  `nnir_media.artifacts` нет UNIQUE `(kind, owner, key)` — дедуп идёт по sha256.
- `enrichment-dataflow` показывает и ночное наполнение, и обогащение, и поиск:
  это один конвейер «источник → каталог → выдача», а не три отдельных.
- Все значения и подписи сверены с кодом; диаграммы не заменяют проверку
  исходников.

## Проверка

Все пять карт прошли автоматические гейты Archify: `validate`, `deliver`,
`check --require-provenance` и `browser-check` в реальном Chromium
(`containment`, `readability`, `viewerChrome`, `themeStates` — pass).
Скриншоты для ручного просмотра есть у sequence-карты.

У части карт `<имя>.finalize-summary.json` остался от первого прогона, когда
Chromium ещё не был найден (browser-check пропущен), а у dataflow первый
`finalize` упёрся в блокировку параллельной доставки. Актуальный результат —
в `<имя>.browser-check.json` (время 03:44) и `<имя>.delivery.json`: доставка
`current`, проверка `pass`.

## Служебные файлы

| Файл | Что это |
|---|---|
| `<имя>.delivery.json` | квитанция доставки: sha256 спецификации и артефакта |
| `<имя>.finalize-summary.json` | итог первого прогона гейтов |
| `<имя>.browser-check.json` | результат проверки в реальном Chromium (containment, читаемость, темы) |
| `<имя>.visual-check.*.png` | скриншоты для ручного просмотра (есть у sequence) |
| `.evidence-stale/` | ранние прогоны, где браузер не был найден (browser-check пропущен) |

Пересобрать карту из исходной спецификации:

```bash
cd ..                       # корень it/
SK=~/.hermes/skills/creative/archify
export ARCHIFY_CHROME=~/.cache/ms-playwright/chromium-1255/chrome-linux64/chrome

node "$SK/bin/archify.mjs" finalize architecture \
  ../.archify/architecture-nnir-20261204-031903/candidate.json \
  docs/diagrams/architecture-overview.html \
  --quality showcase --repo-root . --browser-check
```

Спецификации (JSON) лежат в `../.archify/` относительно корня `it/` — рядом с
рабочей папкой, а не внутри неё. В `docs/diagrams` их не дублируем, чтобы не
путать источник и артефакт. Пути ниже — от корня `it/`:

| Карта | Спецификация |
|---|---|
| architecture | `../.archify/architecture-nnir-20261204-031903/candidate.json` |
| sequence | `../.archify/sequence-nnir-order-20261204-031933/candidate.json` |
| ERD | `../.archify/erd-nnir-20261204/candidate.json` |
| dataflow | `../.archify/dataflow-enrichment-20261204-032125/candidate.json` |
| lifecycle | `../.archify/lifecycle-download-lifecycle-20261204/candidate.json` |
