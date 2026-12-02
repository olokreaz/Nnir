#!/usr/bin/env bash
# Переносит данные текущего стенда (тома Docker) на storage-хост.
# По умолчанию — сухой прогон: показывает, что и куда поедет.
#
#   ./move-data.sh user@192.168.1.50              # посмотреть план
#   ./move-data.sh user@192.168.1.50 --apply      # реально перевезти
#
# Что переносится:
#   it_streams → /srv/nnir/streams   скачанные фильмы, веб-копии, HLS, кадры
#   it_media   → /srv/nnir/media     постеры, фоны, кадры каталога
#   it_pgdata  → /srv/nnir/pgdata    база (переносится ТОЛЬКО на остановленном стенде)
#
# Базу безопаснее переносить дампом, а не каталогом — см. deploy/README.md.
set -euo pipefail

TARGET="${1:?usage: move-data.sh user@host [--apply]}"
MODE="${2:-}"
APPLY=""
[ "$MODE" = "--apply" ] && APPLY="--apply"

STREAMS_SRC="/var/lib/docker/volumes/it_streams/_data"
MEDIA_SRC="/var/lib/docker/volumes/it_media/_data"
PG_SRC="/var/lib/docker/volumes/it_pgdata/_data"

# Без --apply ничего не меняем: rsync в режиме предпросмотра.
RSYNC_FLAGS=(-aH --info=progress2 --delete --rsync-path="sudo rsync")
[ -z "$APPLY" ] && RSYNC_FLAGS+=(--dry-run)

echo "[move] источник -> $TARGET (${APPLY:-dry-run})"

for pair in "$STREAMS_SRC:/srv/nnir/streams" "$MEDIA_SRC:/srv/nnir/media"; do
    src="${pair%%:*}"
    dst="${pair#*:}"
    if [ ! -d "$src" ]; then
        echo "[move] пропуск $src — нет такого тома"
        continue
    fi
    echo "[move] $src -> $TARGET:$dst"
    rsync "${RSYNC_FLAGS[@]}" "$src/" "$TARGET:$dst/"
done

if [ -z "$APPLY" ]; then
    echo
    echo "[move] это был предпросмотр. Запустите с --apply, чтобы перенести."
    echo "[move] базу переносите дампом:"
    echo "        docker exec nnir-postgres pg_dump -U nnir nnir | ssh $TARGET 'docker exec -i nnir-postgres psql -U nnir nnir'"
fi
