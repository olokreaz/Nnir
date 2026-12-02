#!/usr/bin/env bash
# Запускает сайт NNIR в Docker: собирает образ и поднимает контейнер.
set -euo pipefail

cd "$(dirname "$0")"

# Если пользователь попал в группу docker, но сессия её ещё не подхватила,
# запускаем себя заново через newgrp docker.
if ! docker info >/dev/null 2>&1 && grep -q '^docker:.*olokreaz' /etc/group 2>/dev/null; then
    echo "[start] сессия без группы docker — перезапускаю через newgrp docker"
    exec newgrp docker bash "$0"
fi

echo "[start] собираю образы (data, api, web)..."
docker compose build

# Диск для скачиваний: если задан NNIR_STREAMS_DIR (например в .env рядом с
# compose: NNIR_STREAMS_DIR=/mnt/video/nnir), создаём папку и монтируем её.
if [ -n "${NNIR_STREAMS_DIR:-}" ]; then
    echo "[start] скачивания идут на диск: $NNIR_STREAMS_DIR"
    mkdir -p "$NNIR_STREAMS_DIR"
else
    echo "[start] скачивания идут в docker volume (it_streams)."
    echo "        Подключить свой диск: в файле .env укажите NNIR_STREAMS_DIR=/путь/к/диску"
fi

if ! docker volume inspect it_streams >/dev/null 2>&1; then
    echo "[start] первый запуск после разделения: перенос старых данных из SQLite"
    echo "        docker compose run --rm -v it_api-data:/legacy:ro data \\"
    echo "          nnir-migrate -sqlite /legacy/data.db -posters /legacy/posters -media /srv/media"
fi

echo "[start] поднимаю сервисы (postgres, data, api, web, nginx)..."
docker compose up -d

echo "[start] статус:"
docker compose ps

echo ""
echo "Сайт доступен на: http://localhost:8080"