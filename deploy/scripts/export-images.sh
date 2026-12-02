#!/usr/bin/env bash
# Переносит готовые образы на второй хост: там ничего собирать не нужно.
#
#   ./export-images.sh user@192.168.1.50
#   ./export-images.sh user@192.168.1.50 postgres:17-alpine redis:7-alpine
#
# Нужны: docker здесь, docker + zstd на той стороне, ssh без пароля (или ключ).
set -euo pipefail

TARGET="${1:?usage: export-images.sh user@host [image...]}"
shift || true
IMAGES=("$@")
if [ ${#IMAGES[@]} -eq 0 ]; then
    IMAGES=(it-data:latest it-api:latest it-web:latest postgres:17-alpine redis:7-alpine nginx:1.27-alpine)
fi

echo "[export] образы: ${IMAGES[*]}"
echo "[export] цель:   $TARGET"

docker save "${IMAGES[@]}" | zstd -T0 -3 -q | ssh "$TARGET" 'zstd -d -q | docker load'

echo "[export] готово. На хосте проверьте: docker images"
