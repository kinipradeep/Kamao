#!/usr/bin/env bash
# =====================================================================================
#  Kamao installer for a fresh Ubuntu 22.04 / 24.04 server (Linode or any VPS). Run as root.
#
#    curl -fsSL https://raw.githubusercontent.com/kinipradeep/Kamao/main/deploy/install.sh | bash
#  or, with your settings file:
#    KAMAO_CONFIG=/root/kamao.env bash install.sh
#
#  Safe to re-run: it updates code + settings and keeps generated secrets.
#  Settings can also come from environment variables (the Linode StackScript passes them that way).
# =====================================================================================
set -Eeuo pipefail

KAMAO_REPO="${KAMAO_REPO:-https://github.com/kinipradeep/Kamao.git}"
KAMAO_BRANCH="${KAMAO_BRANCH:-main}"
KAMAO_DIR="${KAMAO_DIR:-/opt/kamao}"
KAMAO_CONFIG="${KAMAO_CONFIG:-$KAMAO_DIR/kamao.env}"
KAMAO_DRY_RUN="${KAMAO_DRY_RUN:-0}"           # 1 = only render settings (used by tests)
KAMAO_SKIP_CLONE="${KAMAO_SKIP_CLONE:-0}"
KAMAO_RESTARTED="${KAMAO_RESTARTED:-0}"       # set when the installer restarts itself after an update
CREDS="${KAMAO_CREDS_FILE:-/root/kamao-credentials.txt}"
LOG_TAG="[kamao]"

log()  { printf '\n\033[1;32m%s %s\033[0m\n' "$LOG_TAG" "$*"; }
warn() { printf '\033[1;33m%s WARNING: %s\033[0m\n' "$LOG_TAG" "$*" >&2; }
die()  { printf '\033[1;31m%s ERROR: %s\033[0m\n' "$LOG_TAG" "$*" >&2; exit 1; }
trap 'die "failed at line $LINENO: $BASH_COMMAND (see /var/log/kamao-install.log)"' ERR

# Settings may live in the config file or the environment (StackScript fields).
cfg() {
  local key="$1" val="${!1:-}"
  if [[ -z "$val" && -f "$KAMAO_CONFIG" ]]; then
    val="$(grep -E "^${key}=" "$KAMAO_CONFIG" | tail -1 | cut -d= -f2- || true)"
  fi
  printf '%s' "$val"
}

# ------------------------------------------------------------------ 1. preflight
preflight() {
  [[ $EUID -eq 0 ]] || die "run as root (sudo -i)"
  . /etc/os-release
  [[ "${ID:-}" == "ubuntu" ]] || warn "tested on Ubuntu 22.04/24.04; you have ${PRETTY_NAME:-unknown}"
  local mem_mb; mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
  (( mem_mb >= 3500 )) || warn "only ${mem_mb} MB RAM; 4 GB+ recommended (Linode 4GB or larger)"
}

public_ip() {
  curl -fsS4 --max-time 5 https://api.ipify.org 2>/dev/null \
    || ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if ($i=="src") print $(i+1)}'
}

# ------------------------------------------------------------------ 2. base system
base_system() {
  log "Updating the system and installing base packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get -yq -o Dpkg::Options::=--force-confold upgrade
  apt-get install -yq ca-certificates curl git ufw fail2ban unattended-upgrades python3 jq age
  timedatectl set-timezone Asia/Kolkata || true
  dpkg-reconfigure -f noninteractive unattended-upgrades || true
  systemctl enable --now fail2ban
  if [ -z "$(swapon --show)" ]; then
    log "Adding 2 GB swap"
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
}

# ------------------------------------------------------------------ 3. SSH hardening (only with a key)
harden_ssh() {
  local key; key="$(cfg SSH_PUBKEY)"
  [[ -n "$key" ]] || { warn "no SSH_PUBKEY given: leaving SSH as is (strongly recommended: add one)"; return; }
  log "Creating sudo user 'kamao' with your SSH key; disabling root + password SSH"
  id kamao &>/dev/null || adduser --disabled-password --gecos "" kamao
  usermod -aG sudo kamao
  install -d -m 700 -o kamao -g kamao /home/kamao/.ssh
  grep -qxF "$key" /home/kamao/.ssh/authorized_keys 2>/dev/null || echo "$key" >> /home/kamao/.ssh/authorized_keys
  chown kamao:kamao /home/kamao/.ssh/authorized_keys && chmod 600 /home/kamao/.ssh/authorized_keys
  echo "kamao ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-kamao && chmod 440 /etc/sudoers.d/90-kamao
  cat > /etc/ssh/sshd_config.d/90-kamao.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
EOF
  sshd -t && systemctl reload ssh 2>/dev/null || systemctl reload sshd
}

# ------------------------------------------------------------------ 4. Docker
install_docker() {
  if ! command -v docker &>/dev/null; then
    log "Installing Docker"
    curl -fsSL https://get.docker.com | sh
  fi
  systemctl enable --now docker
  docker compose version &>/dev/null || die "docker compose plugin missing"
  id kamao &>/dev/null && usermod -aG docker kamao || true
}

# ------------------------------------------------------------------ 6. firewall
firewall() {
  log "Firewall: allow SSH, HTTP, HTTPS only (the private app is served on 443 by Caddy, never on its own port)"
  ufw default deny incoming
  ufw default allow outgoing
  ufw allow OpenSSH
  ufw allow 80/tcp
  ufw allow 443/tcp
  ufw --force enable
}

# ------------------------------------------------------------------ 7. code
get_code() {
  if [[ "$KAMAO_SKIP_CLONE" == 1 ]]; then
    :
  elif [[ -d "$KAMAO_DIR/.git" ]]; then
    log "Updating code in $KAMAO_DIR"
    local before; before="$(git -C "$KAMAO_DIR" rev-parse HEAD)"
    git -C "$KAMAO_DIR" fetch --depth=1 origin "$KAMAO_BRANCH"
    git -C "$KAMAO_DIR" checkout -q -B "$KAMAO_BRANCH" FETCH_HEAD
    # bash already holds the old copy of this script, so its steps would run one update late: start the new one
    if [[ "$KAMAO_RESTARTED" != 1 && "$(git -C "$KAMAO_DIR" rev-parse HEAD)" != "$before" ]]; then
      log "Continuing with the updated installer"
      exec env KAMAO_RESTARTED=1 KAMAO_SKIP_CLONE=1 bash "$KAMAO_DIR/deploy/install.sh"
    fi
  else
    log "Downloading Kamao into $KAMAO_DIR"
    git clone --depth=1 --branch "$KAMAO_BRANCH" "$KAMAO_REPO" "$KAMAO_DIR"
  fi
  [[ -f "$KAMAO_CONFIG" ]] || cp "$KAMAO_DIR/deploy/kamao.env.example" "$KAMAO_CONFIG"
  chmod 600 "$KAMAO_CONFIG"
}

# ------------------------------------------------------------------ 8. settings
SUMMARY=""
render_settings() {
  log "Writing settings (.env for the public site, .env.private for Kite + research)"
  SUMMARY="$(python3 "$KAMAO_DIR/deploy/render_env.py" --repo "$KAMAO_DIR" --config "$KAMAO_CONFIG" \
             --ip "${PUBLIC_IP:-}")"
  mkdir -p "$KAMAO_DIR/inbox"
  log "Order switches: $(summary "['orders']")   (KITE_ALLOW_ORDERS / DHAN_ALLOW_ORDERS in $KAMAO_CONFIG)"
}
summary() { python3 -c "import json,sys; print(json.loads(sys.argv[1])$1)" "$SUMMARY"; }

# ------------------------------------------------------------------ 9. start services
compose() { (cd "$KAMAO_DIR" && docker compose "$@"); }

start_services() {
  log "Building and starting containers (first build takes a few minutes)"
  compose pull -q db caddy || true
  compose up -d --build
  log "Waiting for the database and web app"
  for _ in $(seq 1 60); do
    compose exec -T db pg_isready -U invplat &>/dev/null && break; sleep 3
  done
  for _ in $(seq 1 60); do
    compose exec -T web python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" \
      &>/dev/null && return 0
    sleep 3
  done
  compose logs --tail=60 web >&2
  die "web app didn't become healthy"
}

readonly_role() {
  log "Read-only database role for the research service (no access to public users' data)"
  local pw; pw="$(summary "['readonly_password']")"
  compose exec -T db psql -v ON_ERROR_STOP=1 -U invplat invplat <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'kamao_ro') THEN CREATE ROLE kamao_ro LOGIN; END IF;
END \$\$;
ALTER ROLE kamao_ro WITH LOGIN PASSWORD '${pw}';
SQL
  compose exec -T db psql -v ON_ERROR_STOP=1 -U invplat invplat < "$KAMAO_DIR/ops/readonly_grants.sql"
  compose restart research research-scheduler >/dev/null
}

private_admin() {
  local user; user="$(summary "['admin_user']")"
  if grep -q "^Private app admin:" "$CREDS" 2>/dev/null; then return; fi
  log "Creating the private-app admin '$user'"
  local pw; pw="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  # password goes in on stdin: never on a command line (visible in `ps`) or in an environment variable
  if printf '%s\n' "$pw" | compose exec -T research python -m research_private.kite create-admin "$user" --password-stdin \
       >/dev/null 2>&1; then
    ADMIN_LINE="Private app admin: $user / $pw   (one-time: scan the QR, then choose your own password)"
  else
    ADMIN_LINE="Private app admin: already exists (password unchanged)"
  fi
}

site_admin() {
  if grep -q "^Site admin" "$CREDS" 2>/dev/null; then return; fi
  local email; email="$(summary "['site_admin_email']")"
  if [[ -z "$email" ]]; then
    warn "no CONTACT_EMAIL / KAMAO_ADMIN_EMAIL set: run  sudo kamao-admin invite you@example.com --admin"
    return
  fi
  log "Creating a one-time admin invitation for '$email'"
  local out rc=0
  out="$(compose exec -T web python -m invplat.cli invite "$email" --admin --days 14 2>&1)" || rc=$?
  case $rc in
    0) SITE_ADMIN_LINE="Site admin invitation ($email, valid 14 days, works once): $(printf '%s\n' "$out" | tail -1)" ;;
    3) SITE_ADMIN_LINE="Site admin:    $email already has an account (forgot the password? sudo kamao-admin reset-password $email)" ;;
    *) warn "admin invitation failed (exit $rc); run: sudo kamao-admin invite $email --admin" ;;
  esac
}

first_data() {
  log "Loading first data (companies, last 30 days of filings, news). Some sources may block bots; that's OK."
  compose exec -T web python -m invplat.cli companies || warn "company list fetch failed (retried daily)"
  compose exec -T web python -m invplat.cli filings --days 30 || warn "filings fetch failed (retried every 15 min)"
  compose exec -T web python -m invplat.cli news || warn "news fetch failed (retried every 10 min)"
}

# ------------------------------------------------------------------ 10. backups + update helper
timers() {
  log "Nightly backups at 02:15 IST"
  cat > /etc/systemd/system/kamao-backup.service <<EOF
[Unit]
Description=Kamao backup
After=docker.service
[Service]
Type=oneshot
WorkingDirectory=$KAMAO_DIR
ExecStart=$KAMAO_DIR/ops/backup.sh
EOF
  cat > /etc/systemd/system/kamao-backup.timer <<'EOF'
[Unit]
Description=Nightly Kamao backup
[Timer]
OnCalendar=*-*-* 02:15:00
Persistent=true
[Install]
WantedBy=timers.target
EOF
  log "Weekly disk clean-up on Sundays at 04:30 IST"
  cat > /etc/systemd/system/kamao-cleanup.service <<EOF
[Unit]
Description=Kamao disk clean-up (unused Docker images, build cache, journal)
After=docker.service
[Service]
Type=oneshot
WorkingDirectory=$KAMAO_DIR
ExecStart=$KAMAO_DIR/ops/cleanup.sh
EOF
  cat > /etc/systemd/system/kamao-cleanup.timer <<'EOF'
[Unit]
Description=Weekly Kamao disk clean-up
[Timer]
OnCalendar=Sun *-*-* 04:30:00
Persistent=true
[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now kamao-backup.timer
  systemctl enable --now kamao-cleanup.timer
  chmod 755 "$KAMAO_DIR/ops/cleanup.sh"
  ln -sf "$KAMAO_DIR/ops/cleanup.sh" /usr/local/bin/kamao-cleanup
  chmod 755 "$KAMAO_DIR/deploy/update.sh" "$KAMAO_DIR/deploy/breakglass.sh"   # runnable even if checked out without +x
  ln -sf "$KAMAO_DIR/deploy/update.sh" /usr/local/bin/kamao-update
  ln -sf "$KAMAO_DIR/deploy/breakglass.sh" /usr/local/bin/kamao-breakglass
  chmod 755 "$KAMAO_DIR/deploy/admin.sh"
  ln -sf "$KAMAO_DIR/deploy/admin.sh" /usr/local/bin/kamao-admin
}

# ------------------------------------------------------------------ 11. report
report() {
  # keep the admin password line from the first install on re-runs
  if [[ -z "${ADMIN_LINE:-}" || "${ADMIN_LINE:-}" == *"already exists"* ]] && [[ -f "$CREDS" ]]; then
    ADMIN_LINE="$(grep -m1 '^Private app admin:' "$CREDS" || true)"
  fi
  if [[ -z "${SITE_ADMIN_LINE:-}" && -f "$CREDS" ]]; then
    SITE_ADMIN_LINE="$(grep -m1 '^Site admin' "$CREDS" || true)"
  fi
  local domain; domain="$(summary "['domain']")"
  local pdomain; pdomain="$(summary "['private_domain']")"
  local kite; kite="$(summary "['kite_configured']")"
  local ai; ai="$(summary "['ai']")"
  local fd; fd="$(mktemp)"
  {
    echo "Kamao — installed $(date '+%F %H:%M %Z')"
    echo
    echo "Members site:  https://$domain   (invitation-only)"
    echo "Server IPv4:   $PUBLIC_IP   <- whitelist this as your static IP on developers.kite.trade"
    if [[ -n "${SITE_ADMIN_LINE:-}" ]]; then echo "$SITE_ADMIN_LINE"; fi
    echo "${ADMIN_LINE:-Private app admin: see earlier copy of this file}"
    echo "Private app:   https://$pdomain   (DNS: A record $pdomain -> $PUBLIC_IP)"
    echo "Kite redirect: https://$pdomain/kite/callback"
    echo "Kite postback: https://$pdomain/kite/postback"
    echo
    echo "Next steps:"
    echo " 1. Open the site admin invitation above, choose your password and scan the QR code with your"
    echo "    authenticator app. Then invite everyone else from https://$domain/admin/people (invitation-only site)."
    echo "    Locked out? sudo kamao-admin reset-password you@example.com   (or: sudo kamao-admin users)"
    [[ "$kite" == "True" ]] || echo " 2. Add KITE_API_KEY / KITE_API_SECRET to $KAMAO_CONFIG and run: kamao-update"
    echo " 3. On every Kite app set the redirect and postback URLs shown above."
    if [[ "$(summary "['backup_encrypted']")" != "True" ]]; then
      echo " *. Backups are NOT encrypted and stay on this server. On your laptop: age-keygen -o kamao-backup.key"
      echo "    then put its public key in KAMAO_BACKUP_AGE_RECIPIENT in $KAMAO_CONFIG and run: kamao-update"
    fi
    echo " Emergency access / lost phone: sudo kamao-breakglass   (root only; see README)"
    if [[ "$ai" == "[]" ]]; then echo " 4. Add AI keys (Anthropic / Gemini / OpenAI) to $KAMAO_CONFIG and run: kamao-update"; fi
    echo
    echo "Settings: $KAMAO_CONFIG (edit, then run kamao-update). Generated: $KAMAO_DIR/.env and .env.private"
    echo "Logs:     cd $KAMAO_DIR && docker compose logs -f web worker research"
    echo "Backups:  $KAMAO_DIR/backups (nightly 02:15)"
  } > "$fd"
  install -m 600 "$fd" "$CREDS" && rm -f "$fd"
  # Never print the file: this output is also written to the install log.
  log "Done. Read your sign-in details with:  sudo cat $CREDS"
  echo "The passwords there are one-time: each app asks you to choose your own after setting up the authenticator."
  echo "Once you've signed in to both, delete the file:  sudo shred -u $CREDS"
}

main() {
  mkdir -p /var/log 2>/dev/null || true
  if [[ "$KAMAO_DRY_RUN" == 1 ]]; then
    PUBLIC_IP="${PUBLIC_IP:-203.0.113.10}"
    get_code
    render_settings
    echo "$SUMMARY"
    return
  fi
  preflight
  local first=1; [[ -f "$CREDS" ]] && first=0
  PUBLIC_IP="$(public_ip)"
  if [[ "$KAMAO_RESTARTED" != 1 ]]; then      # already done before the restart
    base_system
    harden_ssh
    install_docker
    firewall
  fi
  get_code
  render_settings
  start_services
  readonly_role
  site_admin
  private_admin
  if [[ $first == 1 ]]; then first_data; fi
  timers
  report
}

if [[ "$KAMAO_DRY_RUN" != 1 ]]; then
  ( umask 077; touch /var/log/kamao-install.log ); chmod 600 /var/log/kamao-install.log   # root-only, even if it existed
fi
main "$@" 2>&1 | { if [[ "$KAMAO_DRY_RUN" == 1 || "$KAMAO_RESTARTED" == 1 ]]; then cat; else tee -a /var/log/kamao-install.log; fi; }
