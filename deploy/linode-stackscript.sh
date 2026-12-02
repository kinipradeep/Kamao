#!/bin/bash
# Kamao — one-click Linode deploy (StackScript).
# Paste this file into Linode Cloud Manager > StackScripts > Create StackScript
# (target image: Ubuntu 24.04 LTS), then "Deploy New Linode" from it: fill the form, click Create.
# The install takes ~10 minutes; follow it with:  tail -f /var/log/kamao-install.log
# Your one-time login details end up in /root/kamao-credentials.txt (root-only; never printed to the log).
# Fields you fill in below are kept by Linode with the deployment: leave the Kite/AI secrets blank here
# if you prefer, and add them afterwards in /opt/kamao/kamao.env (then run: sudo kamao-update).
#
# <UDF name="domain" label="Domain for the public site (blank = use <ip>.sslip.io; point your A record at the Linode first)" default="" />
# <UDF name="contact_email" label="Your email (grievance contact + HTTPS notices)" example="you@example.com" />
# <UDF name="ssh_pubkey" label="Your SSH public key (recommended: disables password and root SSH)" default="" />
# <UDF name="admin_email" label="Site admin sign-in email (blank = your email above)" default="" />
# <UDF name="admin_user" label="Private app admin username" default="admin" />
# <UDF name="site_name" label="Site name" default="Kamao" />
# <UDF name="tailscale_authkey" label="Tailscale auth key (optional: reach the private app from phones/laptops)" default="" />
# <UDF name="kite_api_key" label="Kite Connect API key (optional now; can be added later)" default="" />
# <UDF name="kite_api_secret" label="Kite Connect API secret" default="" />
# <UDF name="anthropic_api_key" label="Anthropic API key (optional)" default="" />
# <UDF name="gemini_api_key" label="Gemini API key (optional)" default="" />
# <UDF name="gemini_model" label="Gemini model name (if using Gemini)" default="" />
# <UDF name="openai_api_key" label="OpenAI API key (optional)" default="" />
# <UDF name="openai_model" label="OpenAI model name (if using OpenAI)" default="" />
# <UDF name="branch" label="Git branch" default="main" />
set -euo pipefail
( umask 077; touch /var/log/kamao-install.log ); chmod 600 /var/log/kamao-install.log   # root-only log
exec > >(tee -a /var/log/kamao-install.log) 2>&1

export DEBIAN_FRONTEND=noninteractive
apt-get update -q && apt-get install -yq git curl python3

# Linode exposes the form fields as lower-case variables; the installer reads upper-case ones.
export DOMAIN="${DOMAIN:-${domain:-}}"
export CONTACT_EMAIL="${CONTACT_EMAIL:-${contact_email:-}}"
export SSH_PUBKEY="${SSH_PUBKEY:-${ssh_pubkey:-}}"
export KAMAO_ADMIN_EMAIL="${KAMAO_ADMIN_EMAIL:-${admin_email:-}}"
export KAMAO_ADMIN_USER="${KAMAO_ADMIN_USER:-${admin_user:-admin}}"
export SITE_NAME="${SITE_NAME:-${site_name:-Kamao}}"
export TAILSCALE_AUTHKEY="${TAILSCALE_AUTHKEY:-${tailscale_authkey:-}}"
export KITE_API_KEY="${KITE_API_KEY:-${kite_api_key:-}}"
export KITE_API_SECRET="${KITE_API_SECRET:-${kite_api_secret:-}}"
export ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-${anthropic_api_key:-}}"
export GEMINI_API_KEY="${GEMINI_API_KEY:-${gemini_api_key:-}}"
export GEMINI_MODEL="${GEMINI_MODEL:-${gemini_model:-}}"
export OPENAI_API_KEY="${OPENAI_API_KEY:-${openai_api_key:-}}"
export OPENAI_MODEL="${OPENAI_MODEL:-${openai_model:-}}"
export KAMAO_BRANCH="${KAMAO_BRANCH:-${branch:-main}}"
export KAMAO_DIR=/opt/kamao

git clone --depth=1 --branch "$KAMAO_BRANCH" https://github.com/kinipradeep/Kamao.git "$KAMAO_DIR" 2>/dev/null \
  || git -C "$KAMAO_DIR" pull --ff-only
bash "$KAMAO_DIR/deploy/install.sh"
