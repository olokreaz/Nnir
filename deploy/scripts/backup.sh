#!/usr/bin/env bash
# Бэкап стенда: дамп Postgres + постеры/артефакты. Фильмы (streams) не трогаем —
# они перекачиваются, а диск занимают больше всего.
#
#   ./deploy/scripts/backup.sh [каталог]
#   RETENTION_DAYS=14 ./deploy/scripts/backup.sh /srv/backups
#
# Работает через docker: на хосте не нужны ни pg_dump, ни tar.
set -euo pipefail

DEST="${1:-backups}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"
PG_USER="${NNIR_PG_USER:-nnir}"
PG_DB="${NNIR_PG_DB:-nnir}"
STAMP="$(date +%Y-%m-%d_%H%M)"

mkdir -p "$DEST"
DUMP="$DEST/nnir-$STAMP.dump"
MEDIA="$DEST/nnir-media-$STAMP.tar.gz"

echo "[backup] база -> $DUMP"
docker exec -i nnir-postgres pg_dump -U "$PG_USER" -d "$PG_DB" -Fc > "$DUMP"
echo "[backup] база: $(du -h "$DUMP" | cut -f1)"

# Артефакты (постеры, кадры, HLS) — том it_media. Потоково, без промежуточных файлов.
echo "[backup] артефакты -> $MEDIA"
docker run --rm -v it_media:/src:ro alpine sh -c 'cd /src && tar -czf - .' > "$MEDIA"
echo "[backup] артефакты: $(du -h "$MEDIA" | cut -f1)"

# Чистим старое, чтобы бэкапы не съели диск.
find "$DEST" -maxdepth 1 -name 'nnir-*.dump' -mtime "+$RETENTION_DAYS" -print -delete
find "$DEST" -maxdepth 1 -name 'nnir-media-*.tar.gz' -mtime "+$RETENTION_DAYS" -print -delete

echo "[backup] готово: $DUMP"
echo "[backup] восстановление: cat $DUMP | docker exec -i nnir-postgres pg_restore -U $PG_USER -d $PG_DB --clean --if-exists"
