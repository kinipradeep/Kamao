#!/usr/bin/env bash
# Update Kamao on the server: backup -> pull latest code -> re-apply settings -> rebuild -> health check.
# Installed as /usr/local/bin/kamao-update. Run after editing /opt/kamao/kamao.env too.
set -Eeuo pipefail
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
cd "$KAMAO_DIR"
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
echo "[kamao] backup first"
./ops/backup.sh || echo "[kamao] backup failed — continuing (check disk space)"
echo "[kamao] updating code and settings"
KAMAO_SKIP_CLONE=0 bash deploy/install.sh
docker image prune -f >/dev/null
echo "[kamao] update complete"
