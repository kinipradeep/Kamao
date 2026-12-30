#!/usr/bin/env bash
# Restore Kamao from a backup made by ops/backup.sh. Root, on the server, after a normal install.
#
#   sudo ops/restore.sh DATE [IDENTITY_FILE]
#     DATE           e.g. 2026-12-01 (files backups/*-DATE.*)
#     IDENTITY_FILE  your age private key (kamao-backup.key), for encrypted backups. Copy it to the
#                    server only for the restore, then delete it (shred -u).
#
# New server after a loss: run the installer as usual, copy the backup files into /opt/kamao/backups
# (e.g. rclone copy kamao-backup:kamao-backups /opt/kamao/backups --include "*DATE*"), then run this.
# It REPLACES the current database, files, private data and (if present) keys, then run: sudo kamao-update
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
DATE="${1:?usage: restore.sh DATE [IDENTITY_FILE]}"
KEY="${2:-}"
cd "$(dirname "$0")/.."
PROJECT="$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | cut -d= -f2 || true)"
PROJECT="${PROJECT:-kamao}"

src() {   # print a backup file to stdout, decrypting if needed
  if [[ -f "backups/$1.age" ]]; then
    [[ -n "$KEY" && -f "$KEY" ]] || { echo "backups/$1.age is encrypted: pass your age key file" >&2; exit 1; }
    age -d -i "$KEY" "backups/$1.age"
  elif [[ -f "backups/$1" ]]; then
    cat "backups/$1"
  else
    echo "missing backups/$1(.age)" >&2; exit 1
  fi
}
have() { [[ -f "backups/$1.age" || -f "backups/$1" ]]; }

for f in "db-$DATE.dump" "files-$DATE.tgz" "private-$DATE.tgz"; do have "$f" || { echo "missing backups/$f" >&2; exit 1; }; done
# Check every archive decrypts before touching anything.
magic=$(src "db-$DATE.dump" | head -c 5 || true)      # head closes the pipe early; that isn't a failure
[ "$magic" = PGDMP ] || { echo "database dump unreadable" >&2; exit 1; }
for f in "files-$DATE.tgz" "private-$DATE.tgz"; do src "$f" | tar tzf - >/dev/null; done
if have "secrets-$DATE.tgz"; then src "secrets-$DATE.tgz" | tar tzf - >/dev/null; fi

echo "This REPLACES the database, files, private data${KEY:+ and keys} with the backup from $DATE."
read -r -p "Type RESTORE to continue: " ok
[[ "$ok" == "RESTORE" ]] || { echo "cancelled"; exit 1; }

docker compose down
if have "secrets-$DATE.tgz"; then
  mkdir -p pre-restore && chmod 700 pre-restore
  for f in kamao.env .env .env.private; do [[ -f "$f" ]] && cp -p "$f" "pre-restore/$f"; done
  src "secrets-$DATE.tgz" | tar xzf - -C .
  if [[ -f .kamao.env.backup ]]; then mv .kamao.env.backup kamao.env; fi
  chmod 600 kamao.env .env .env.private 2>/dev/null || true
  echo "keys restored (previous ones kept in pre-restore/)"
  # the database was initialised with the new install's password: recreate it with the restored one
  docker volume rm "${PROJECT}_pgdata" >/dev/null
fi
docker compose up -d db
for _ in $(seq 1 60); do docker compose exec -T db pg_isready -U invplat &>/dev/null && break; sleep 2; done
src "db-$DATE.dump" | docker compose exec -T db pg_restore -U invplat -d invplat --clean --if-exists --no-owner
for pair in "appdata:files" "privatedata:private"; do
  vol="${pair%%:*}"; name="${pair##*:}"
  src "$name-$DATE.tgz" | docker run --rm -i -v "${PROJECT}_${vol}:/v" alpine \
    sh -c 'find /v -mindepth 1 -delete && tar xzf - -C /v'
done
echo "Restored $DATE. Now run: sudo kamao-update   (re-applies settings, roles and starts everything)"
[[ -n "$KEY" ]] && echo "Then remove the key from this server: shred -u $KEY"
exit 0
