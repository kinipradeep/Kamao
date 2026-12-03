#!/usr/bin/env bash
# kamao-admin: manage admin accounts from the server (root only). Installed as /usr/local/bin/kamao-admin.
#   sudo kamao-admin setup                            choose admin email/username + passwords (both apps)
#   sudo kamao-admin invite you@example.com --admin   one-time invitation link (members: no --admin)
#   sudo kamao-admin users                            list members' site accounts
#   sudo kamao-admin reset-password you@example.com   one-time temporary password
#   sudo kamao-admin reset-mfa you@example.com        remove the authenticator (lost phone)
#   sudo kamao-admin make-admin you@example.com
#   sudo kamao-admin disable | enable you@example.com
#   sudo kamao-admin purge [--dry-run]                delete old data in both apps (also runs every Sunday)
# Everything else (people, invitations, activity log, running agents) is in the web admin at /admin.
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
CFG="${KAMAO_CONFIG:-$KAMAO_DIR/kamao.env}"
MIN_PW=12          # the private app needs 12+, so one rule works for both

cfg() { grep -E "^$1=" "$CFG" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"'"'" || true; }

ask_password() {   # $1 = label; prints the chosen password on stdout, prompts go to the terminal
  local p1 p2
  while true; do
    read -rsp "   Password for $1 ($MIN_PW+ characters): " p1 </dev/tty; echo >/dev/tty
    if (( ${#p1} < MIN_PW )); then echo "   Too short, try again." >/dev/tty; continue; fi
    if (( $(printf '%s' "$p1" | wc -c) > 72 )); then echo "   Too long (max 72 bytes), try again." >/dev/tty; continue; fi
    read -rsp "   Type it again: " p2 </dev/tty; echo >/dev/tty
    if [[ "$p1" != "$p2" ]]; then echo "   They didn't match, try again." >/dev/tty; continue; fi
    printf '%s' "$p1"
    return
  done
}

setup() {
  [[ -t 0 || -e /dev/tty ]] || { echo "kamao-admin setup needs a terminal"; exit 1; }
  cd "$KAMAO_DIR"
  local email user site_pw priv_pw same domain pdomain
  domain="$(grep -E '^DOMAIN=' .env 2>/dev/null | cut -d= -f2-)"
  pdomain="$(grep -E '^PRIVATE_DOMAIN=' .env 2>/dev/null | cut -d= -f2-)"
  echo
  echo "Admin accounts. Passwords are typed here and never shown or saved in a file."
  echo
  echo "1) Members' site${domain:+ (https://$domain)}"
  local def_email; def_email="$(cfg KAMAO_ADMIN_EMAIL)"; [[ -n "$def_email" ]] || def_email="$(cfg CONTACT_EMAIL)"
  read -rp "   Admin email${def_email:+ [$def_email]}: " email </dev/tty
  email="${email:-$def_email}"
  [[ "$email" == *@*.* ]] || { echo "   That doesn't look like an email address."; exit 1; }
  site_pw="$(ask_password "$email")"
  echo
  echo "2) Private trading app${pdomain:+ (https://$pdomain)}"
  local def_user; def_user="$(cfg KAMAO_ADMIN_USER)"; def_user="${def_user:-admin}"
  read -rp "   Admin username [$def_user]: " user </dev/tty
  user="${user:-$def_user}"
  read -rp "   Use the same password as the members' site? [y/N]: " same </dev/tty
  if [[ "$same" =~ ^[Yy] ]]; then priv_pw="$site_pw"; else priv_pw="$(ask_password "$user")"; fi
  echo
  # passwords go in on stdin: never on a command line (visible in `ps`) or in an environment variable
  printf '%s\n' "$site_pw" | docker compose exec -T web python -m invplat.cli set-admin "$email"
  printf '%s\n' "$priv_pw" | docker compose exec -T research python -m research_private.kite set-admin "$user"
  unset site_pw priv_pw
  echo
  echo "Done. Sign in with these. If an authenticator isn't set up yet, you'll scan a QR code at first sign-in"
  echo "(both apps require it for admins). Any one-time passwords in /root/kamao-credentials.txt no longer work:"
  echo "    sudo shred -u /root/kamao-credentials.txt"
}

case "${1:-help}" in
  setup) setup ;;
  purge)
    cd "$KAMAO_DIR"
    shift
    docker compose exec -T web python -m invplat.cli purge "$@"
    docker compose exec -T research python -m research_private.kite purge "$@" ;;
  invite|users|reset-password|reset-mfa|make-admin|disable|enable)
    cd "$KAMAO_DIR"
    exec docker compose exec -T web python -m invplat.cli "$@" ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
