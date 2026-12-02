#!/usr/bin/env bash
# Подготовка хоста под стенд (идемпотентно). Ничего не собирает — только ставит
# докер, каталоги и swap. Запускать на новом хосте до docker compose up.
#
#   ./deploy/scripts/prepare-host.sh --check   # только показать, что будет сделано
#   sudo ./deploy/scripts/prepare-host.sh      # применить
#
# Поддерживает Debian/Ubuntu (apt) и Arch (pacman) — второй ноут у нас Ryoku.
set -euo pipefail

CHECK=0
[ "${1:-}" = "--check" ] && CHECK=1

run() {
    if [ "$CHECK" = "1" ]; then
        echo "  [check] $*"
    else
        echo "  [run] $*"
        "$@"
    fi
}

say() { echo "[host] $*"; }

# --- 1. Докер -----------------------------------------------------------------
if command -v docker >/dev/null 2>&1; then
    say "docker уже есть: $(docker --version)"
else
    if command -v pacman >/dev/null 2>&1; then
        run pacman -Sy --needed --noconfirm docker docker-compose zstd rsync
        run systemctl enable --now docker
    elif command -v apt-get >/dev/null 2>&1; then
        run apt-get update
        run apt-get install -y docker.io docker-compose-plugin zstd rsync
        run systemctl enable --now docker
    else
        say "не узнал пакетный менеджер — поставьте docker вручную"
    fi
fi

if id -nG "$SUDO_USER" 2>/dev/null | grep -qw docker || id -nG "$USER" | grep -qw docker; then
    say "пользователь уже в группе docker"
else
    TARGET_USER="${SUDO_USER:-$USER}"
    run usermod -aG docker "$TARGET_USER"
    say "перезайдите в сессию, чтобы группа применилась"
fi

# --- 2. Каталоги --------------------------------------------------------------
for d in /srv/nnir/streams /srv/nnir/media /srv/nnir/pgdata /srv/nnir/backups; do
    run mkdir -p "$d"
done
# pgdata требует строгие права, иначе postgres откажется стартовать.
run chmod 700 /srv/nnir/pgdata

# --- 3. Swap, если памяти мало ------------------------------------------------
MEM_MB=$(awk '/MemTotal/ {printf "%d", $2/1024}' /proc/meminfo)
say "памяти: ${MEM_MB} МБ"
SWAP_FILE=/swapfile-nnir
if [ "$MEM_MB" -lt 4096 ] && [ ! -f "$SWAP_FILE" ]; then
    say "мало RAM — создаю swap 2 ГБ ($SWAP_FILE)"
    run fallocate -l 2G "$SWAP_FILE"
    run chmod 600 "$SWAP_FILE"
    run mkswap "$SWAP_FILE"
    run swapon "$SWAP_FILE"
    if ! grep -q "$SWAP_FILE" /etc/fstab 2>/dev/null; then
        if [ "$CHECK" = "1" ]; then
            echo "  [check] добавить $SWAP_FILE в /etc/fstab"
        else
            echo "$SWAP_FILE none swap sw 0 0" >> /etc/fstab
        fi
    fi
else
    say "swap не нужен (или уже есть): $(swapon --show=NAME,SIZE --noheadings 2>/dev/null | tr '\n' ' ')"
fi

# --- 4. Firewall: 8100 только для edge ---------------------------------------
say "не забудьте закрыть 8100 снаружи (ufw/firewalld), открыть только edge-хосту:"
echo "    ufw allow from <edge-ip> to any port 8100 proto tcp"
echo "    ufw deny 8100/tcp"

# --- 5. Автозапуск и бэкап ----------------------------------------------------
say "юниты для systemd лежат в deploy/systemd/ — установите по README:"
echo "    nnir-backup.timer  — ежедневный дамп базы и артефактов"
say "готово. Дальше: deploy/README.md (образы → данные → up)"
