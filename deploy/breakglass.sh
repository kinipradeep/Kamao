#!/usr/bin/env bash
# Kamao break-glass and account recovery. Root only, on the server. Installed as: kamao-breakglass
#
#   kamao-breakglass on [MINUTES]            emergency account in the private app (default 60, max 240)
#   kamao-breakglass off | status
#   kamao-breakglass stop-trading [REASON]   switch trading off on every Zerodha account now
#   kamao-breakglass reset-mfa private USERNAME | site EMAIL
#   kamao-breakglass reset-password private USERNAME | site EMAIL
#   kamao-breakglass audit                   private app activity log
#
# Passwords are printed to this terminal only: never written to a file or log.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo kamao-breakglass $*" >&2; exit 1; }
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
cd "$KAMAO_DIR"
private() { docker compose exec -T research python -m research_private.kite "$@"; }
site() { docker compose exec -T web python -m invplat.cli "$@"; }
logger -t kamao-breakglass -p auth.warning "kamao-breakglass $* by ${SUDO_USER:-root}" || true

cmd="${1:-}"; shift || true
case "$cmd" in
  on)           private breakglass on --minutes "${1:-60}" ;;
  off|status)   private breakglass "$cmd" ;;
  stop-trading) private emergency-stop --reason "${*:-stopped from server by ${SUDO_USER:-root}}" ;;
  audit)        private audit --limit "${1:-30}" ;;
  reset-mfa|reset-password)
    app="${1:-}"; who="${2:-}"
    [[ -n "$who" ]] || { echo "usage: kamao-breakglass $cmd private USERNAME | site EMAIL" >&2; exit 2; }
    case "$app" in
      private) private "$cmd" "$who" ;;
      site)    site "$cmd" "$who" ;;
      *) echo "first argument must be 'private' or 'site'" >&2; exit 2 ;;
    esac ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
