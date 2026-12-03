#!/usr/bin/env bash
# kamao-admin: manage site accounts from the server (root only). Installed as /usr/local/bin/kamao-admin.
#   sudo kamao-admin invite you@example.com --admin   one-time invitation link (members: no --admin)
#   sudo kamao-admin users                            list accounts
#   sudo kamao-admin reset-password you@example.com   one-time temporary password
#   sudo kamao-admin reset-mfa you@example.com        remove the authenticator (lost phone)
#   sudo kamao-admin make-admin you@example.com
#   sudo kamao-admin disable | enable you@example.com
# Everything else (people, invitations, activity log, running agents) is in the web admin at /admin.
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
case "${1:-help}" in
  invite|users|reset-password|reset-mfa|make-admin|disable|enable) ;;
  *) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac
cd "$KAMAO_DIR"
exec docker compose exec -T web python -m invplat.cli "$@"
