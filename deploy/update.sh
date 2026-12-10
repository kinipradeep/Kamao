#!/usr/bin/env bash
# Update Kamao on the server: backup -> pull latest code -> re-apply settings -> rebuild -> health check.
# Installed as /usr/local/bin/kamao-update. Run after editing /opt/kamao/kamao.env too.
#   sudo kamao-update            asks at the end whether to set/change the admin accounts (in a terminal)
#   sudo kamao-update --admin    goes straight to choosing admin email/username + passwords
#   sudo kamao-update --no-admin never asks (for scripts)
set -Eeuo pipefail
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
cd "$KAMAO_DIR"
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
ADMIN="ask"
for arg in "$@"; do
  case "$arg" in
    --admin) ADMIN="yes" ;;
    --no-admin) ADMIN="no" ;;
    *) echo "unknown option: $arg (use --admin or --no-admin)"; exit 1 ;;
  esac
done
echo "[kamao] backup first"
./ops/backup.sh || echo "[kamao] backup failed — continuing (check disk space)"
echo "[kamao] updating code and settings"
KAMAO_SKIP_CLONE=0 bash deploy/install.sh
bash ops/cleanup.sh | tail -1 || true          # old images / build cache from earlier updates
echo "[kamao] update complete"
if [[ "$ADMIN" == "ask" && -t 0 && -t 1 ]]; then
  read -rp "Set or change the admin accounts and passwords now? [y/N]: " ans
  [[ "$ans" =~ ^[Yy] ]] && ADMIN="yes"
fi
if [[ "$ADMIN" == "yes" ]]; then
  bash "$KAMAO_DIR/deploy/admin.sh" setup
fi
