#!/usr/bin/env bash
# Nightly: crontab -e ->  15 2 * * * /opt/invplat/ops/backup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
STAMP=$(date +%F)
mkdir -p backups
docker compose exec -T db pg_dump -U invplat -Fc invplat > "backups/db-$STAMP.dump"
docker run --rm -v invplat_appdata:/data -v "$PWD/backups":/b alpine tar czf "/b/files-$STAMP.tgz" -C /data pdfs inbox
find backups -mtime +14 -delete
# then copy backups/ off the VM, e.g. to Linode Object Storage with rclone:
# rclone copy backups linode:invplat-backups
