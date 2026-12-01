#!/usr/bin/env bash
# Nightly backup (installed as a systemd timer by deploy/install.sh):
#   public Postgres dump + app files (filing PDFs, inbox) + private research volume (encrypted
#   Kite tokens, private DB, predictions). Keeps 14 days locally; copy off-box with rclone if configured.
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT="${COMPOSE_PROJECT_NAME:-$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | cut -d= -f2 || true)}"
PROJECT="${PROJECT:-kamao}"
STAMP=$(date +%F)
mkdir -p backups
chmod 700 backups
docker compose exec -T db pg_dump -U invplat -Fc invplat > "backups/db-$STAMP.dump"
docker run --rm -v "${PROJECT}_appdata:/data:ro" -v "$PWD/backups:/b" alpine \
  tar czf "/b/files-$STAMP.tgz" -C /data .
docker run --rm -v "${PROJECT}_privatedata:/private:ro" -v "$PWD/backups:/b" alpine \
  tar czf "/b/private-$STAMP.tgz" -C /private .
chmod 600 backups/*
find backups -type f -mtime +14 -delete
if command -v rclone >/dev/null && rclone listremotes | grep -q '^kamao-backup:'; then
  rclone copy backups kamao-backup:kamao-backups --max-age 48h
fi
echo "backup ok: $STAMP"
