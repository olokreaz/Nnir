# Заготовка разнесённого стенда

Сейчас всё живёт на одной машине и запускается общим `../docker-compose.yml`.
Здесь лежат два готовых compose-файла и скрипты, чтобы при появлении второго
хоста разнести сервисы без сборки и без правок кода.

```
storage (слабый хост)              edge (главная машина)
├── postgres  ─┐                   ├── redis
└── data      ─┴─ файлы, база,      ├── api  ──HTTP──┐
    стриминг, качалка              ├── web (SSR)    │ NNIR_DATA_URL
                                   └── nginx ───────┴──► storage:8100
                                        ↑ браузер (единственный порт)
```

Ключевая мысль: **data — самодостаточная коробка**. Он владеет Postgres, файлами
и стримингом, поэтому переезжает целиком, а `api` и `web` остаются stateless и
просто начинают ходить на другой адрес.

> Как из этого сделать «почти прод» (CI, бэкапы, автозапуск, что брать из
> инструментов деплоя и чего не брать) — `PROD.md` в этой же папке.

## Что нужно на хостах

| | storage | edge |
|---|---|---|
| docker + compose | да | да |
| сборка (go, node) | **нет** | **нет** |
| образы | `it-data`, `postgres:17-alpine` | `it-api`, `it-web`, `redis:7-alpine`, `nginx:1.27-alpine` |
| память в простое | ~50 МБ (postgres + data) | ~100 МБ (api 62 + web 30 + redis 10) |

## Порядок

1. **Секреты.** Скопируйте `deploy/.env.example` в `deploy/.env` и заполните:
   `NNIR_DATA_TOKEN` и пароль БД должны быть одинаковыми на обоих хостах.

2. **Образы.** Собрать здесь (на машине с тулчейном) и перевезти — там ничего не
   собирается:

   ```bash
   docker compose build data api web
   ./deploy/scripts/export-images.sh user@storage
   ./deploy/scripts/export-images.sh user@edge
   ```

3. **Каталоги и данные на storage.**

   ```bash
   sudo mkdir -p /srv/nnir/{streams,media,pgdata}
   ./deploy/scripts/move-data.sh user@storage            # предпросмотр
   ./deploy/scripts/move-data.sh user@storage --apply    # перенос файлов
   ```

   Базу — дампом (безопаснее копирования каталога):

   ```bash
   docker exec nnir-postgres pg_dump -U nnir -Fc nnir | ssh user@storage 'cat > /tmp/nnir.dump'
   ssh user@storage 'docker exec -i nnir-storage-postgres-1 pg_restore -U nnir -d nnir /tmp/nnir.dump'
   ```

4. **Storage.**

   ```bash
   cd deploy/storage
   docker compose --env-file ../.env up -d
   curl -H "X-Data-Token: $NNIR_DATA_TOKEN" http://storage:8100/internal/health
   ```

5. **Edge.** В `deploy/.env` укажите адрес storage и поднимите:

   ```bash
   DATA_UPSTREAM=storage:8100
   NNIR_DATA_URL=http://storage:8100
   cd deploy/edge && docker compose --env-file ../.env up -d
   ```

   Сайт на `http://edge:8080`. Стриминг идёт через nginx на edge
   (`proxy_pass` на `${DATA_UPSTREAM}`), поэтому для браузера всё остаётся
   same-origin — куки, относительные HLS-сегменты и `?token=` работают как раньше.

## Firewall и сеть

```bash
# на storage: 8100 только с edge, 5432 наружу не публиковать
sudo ufw allow from 192.168.1.10 to any port 8100 proto tcp
```

Оценка канала: 1080p HEVC BDRip — 20–40 Мбит/с, гигабит даёт запас на
несколько зрителей; Wi-Fi 2.4 ГГц может подтормаживать на перемотке.

## Что помнить

- Хост storage стал точкой отказа: уснул — сайт отдаёт ошибки. Отключите сон,
  держите `restart: unless-stopped` и healthcheck (он уже в compose).
- На слабом CPU: `NNIR_HLS=0` (HLS-перекодирование — часы и все ядра),
  `NNIR_JOB_WORKERS=1`, `NNIR_TORRENT=1` — качалка пишет сразу на склад.
- Postgres держите рядом с файлами (оба на storage): иначе каждый запрос
  метаданных пойдёт по сети.
- Бэкап: `pgdata` и `media` маленькие — их можно тянуть ночью; `streams` при
  потере перекачивается заново.
- Шаблон nginx (`nginx/default.conf.template`) подставляет только
  `${DATA_UPSTREAM}`, `${API_UPSTREAM}`, `${WEB_UPSTREAM}` — фильтр
  `NGINX_ENVSUBST_FILTER` не даёт envsubst съесть `$http_host`, `$uri` и прочее.

## Откат на одну машину

```bash
cd deploy/storage && docker compose down
cd deploy/edge && docker compose down
cd ../.. && docker compose up -d        # прежний общий стенд
```

Данные не трогаются: они лежат в тех же каталогах `/srv/nnir/*`, общий compose
читает их через `NNIR_STREAMS_DIR`/`NNIR_MEDIA_DIR`.
