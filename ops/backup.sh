#!/usr/bin/env bash
# Nightly backup (systemd timer from deploy/install.sh; also run by kamao-update).
#
# What: public Postgres dump, app files (filing PDFs, inbox), the private research volume (encrypted
# Kite tokens, private DB, predictions) and, when encryption is on, the settings + keys
# (kamao.env, .env, .env.private). Without the keys a restore can't read authenticator secrets or
# saved Zerodha logins, so they must travel with the data — encrypted.
#
# Encryption: set KAMAO_BACKUP_AGE_RECIPIENT (an `age1...` public key) in kamao.env. Make the key pair
# OFF the server (age-keygen -o kamao-backup.key on your laptop) and keep the private key offline:
# the server can write backups but can't read them. Archives are encrypted as they are written, so
# no plaintext copy touches the disk.
# Without a recipient: plaintext local backups only (no keys), and NOTHING is copied off-site.
# Keeps 14 days locally; copies the last 48 h off-site with rclone if a 'kamao-backup' remote exists.
set -euo pipefail
cd "$(dirname "$0")/.."
KAMAO_CONFIG="${KAMAO_CONFIG:-$PWD/kamao.env}"
PROJECT="${COMPOSE_PROJECT_NAME:-$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | cut -d= -f2 || true)}"
PROJECT="${PROJECT:-kamao}"
RECIPIENT="${KAMAO_BACKUP_AGE_RECIPIENT:-$(grep -E '^KAMAO_BACKUP_AGE_RECIPIENT=' "$KAMAO_CONFIG" 2>/dev/null \
            | tail -1 | cut -d= -f2- | tr -d '"'"'"' ' || true)}"
STAMP=$(date +%F)
umask 077
mkdir -p backups
chmod 700 backups

if [[ -n "$RECIPIENT" ]]; then
  [[ "$RECIPIENT" =~ ^age1[0-9a-z]{58}$ ]] || { echo "KAMAO_BACKUP_AGE_RECIPIENT is not an age public key" >&2; exit 1; }
  command -v age >/dev/null || { echo "age is not installed (apt-get install age)" >&2; exit 1; }
  out() { age -r "$RECIPIENT" -o "backups/$1.age"; }
  SUFFIX=.age
else
  out() { cat > "backups/$1"; }
  SUFFIX=""
  echo "WARNING: backups are NOT encrypted (set KAMAO_BACKUP_AGE_RECIPIENT in kamao.env)." >&2
  echo "         Keys are not included and nothing is copied off-site until encryption is on." >&2
fi

docker compose exec -T db pg_dump -U invplat -Fc invplat | out "db-$STAMP.dump"
docker run --rm -v "${PROJECT}_appdata:/data:ro" alpine tar czf - -C /data . | out "files-$STAMP.tgz"
docker run --rm -v "${PROJECT}_privatedata:/private:ro" alpine tar czf - -C /private . | out "private-$STAMP.tgz"
if [[ -n "$RECIPIENT" ]]; then
  secrets=()
  for f in kamao.env .env .env.private; do [[ -f "$f" ]] && secrets+=("$f"); done
  if [[ -n "$KAMAO_CONFIG" && -f "$KAMAO_CONFIG" && "$KAMAO_CONFIG" != "$PWD/kamao.env" ]]; then
    cp "$KAMAO_CONFIG" .kamao.env.backup && secrets+=(.kamao.env.backup)
  fi
  tar czf - "${secrets[@]}" | out "secrets-$STAMP.tgz"
  rm -f .kamao.env.backup
fi
chmod 600 backups/*
find backups -type f -mtime +14 -delete

if command -v rclone >/dev/null && grep -q '^kamao-backup:' <<<"$(rclone listremotes)"; then
  if [[ -n "$RECIPIENT" ]]; then
    rclone copy backups kamao-backup:kamao-backups --include '*.age' --max-age 48h
  else
    echo "WARNING: off-site copy skipped: backups are not encrypted." >&2
  fi
fi
echo "backup ok: $STAMP${SUFFIX:+ (encrypted)}"
