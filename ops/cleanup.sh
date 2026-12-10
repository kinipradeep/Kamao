#!/usr/bin/env bash
# Weekly disk clean-up of the server (systemd timer, Sunday 04:30 IST; also run by kamao-update).
#   sudo kamao-cleanup           clean and print disk use before / after
#   sudo kamao-cleanup --dry-run only show what would be cleaned
#
# Removes only things that can be rebuilt or downloaded again:
#   Docker images not used by any container, older than 7 days (the newest stay, for a quick roll-back)
#   Docker build cache older than 7 days (every kamao-update adds to it)
#   stopped containers
#   system journal beyond 200 MB, apt's downloaded package cache
#   backups older than 14 days (backup.sh already does this; repeated here in case backups stopped)
# Never touches: Docker volumes (the databases, private data, certificates), kamao.env, current backups.
# The databases' own old rows are cleaned by the apps' housekeeping (Sunday 03:10 and 03:40 IST).
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
DRY=0
[[ "${1:-}" == "--dry-run" ]] && DRY=1

used() { df -h --output=pcent,avail / | tail -1 | awk '{print $1" used, "$2" free"}'; }
echo "[kamao] disk before: $(used)"
docker system df || true

if (( DRY )); then
  echo "[kamao] dry run: would remove"
  docker image ls --filter dangling=true -q | wc -l | xargs echo "  dangling images:"
  docker builder du 2>/dev/null | tail -1 | sed 's/^/  build cache: /' || true
  journalctl --disk-usage 2>/dev/null | sed 's/^/  /' || true
  find backups -type f -mtime +14 2>/dev/null | wc -l | xargs echo "  backups older than 14 days:"
  exit 0
fi

docker container prune -f >/dev/null
docker image prune -af --filter "until=168h" >/dev/null
docker builder prune -af --filter "until=168h" >/dev/null 2>&1 || true
journalctl --vacuum-size=200M >/dev/null 2>&1 || true
apt-get clean >/dev/null 2>&1 || true
[[ -d backups ]] && find backups -type f -mtime +14 -delete

echo "[kamao] disk after:  $(used)"
pct=$(df --output=pcent / | tail -1 | tr -dc '0-9')
if (( pct >= 85 )); then
  echo "[kamao] WARNING: the disk is ${pct}% full. Biggest Docker volumes:" >&2
  docker system df -v 2>/dev/null | awk '/VOLUME NAME/,/^$/' | sort -k3 -h | tail -5 >&2 || true
fi
