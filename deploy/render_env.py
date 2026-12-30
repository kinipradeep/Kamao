#!/usr/bin/env python3
"""Render .env (public site) and .env.private (Kite + research) from one settings file.

Precedence
  settings (non-secret): environment (e.g. Linode StackScript fields) > kamao.env > existing files > defaults
  secrets:               existing files > kamao.env > environment > freshly generated
so re-running the installer never rotates secrets by accident (which would log everyone out and
make encrypted Kite tokens / MFA secrets unreadable), but you can change settings and re-run.

Usage: render_env.py --repo /opt/kamao [--config /opt/kamao/kamao.env] [--ip 1.2.3.4]
"""
from __future__ import annotations
import argparse
import base64
import ipaddress
import json
import os
import re
import secrets
import sys
from pathlib import Path

SECRETS = ["POSTGRES_PASSWORD", "SECRET_KEY", "MFA_KEY", "KITE_TOKEN_KEY", "PRIVATE_SECRET_KEY",
           "READONLY_DB_PASSWORD", "CHARTINK_WEBHOOK_SECRET"]
FERNET = {"MFA_KEY", "KITE_TOKEN_KEY"}
DEFAULTS = {
    "SITE_NAME": "Kamao", "CONTACT_EMAIL": "", "DOMAIN": "", "KAMAO_ADMIN_USER": "admin",
    "KAMAO_ADMIN_EMAIL": "", "KAMAO_BACKUP_AGE_RECIPIENT": "",
    "KITE_API_KEY": "", "KITE_API_SECRET": "", "KITE_ALLOW_ORDERS": "0", "DHAN_ALLOW_ORDERS": "0", "KITE_WATCHLIST": "", "BENCHMARK": "NIFTY 50",
    "ANTHROPIC_API_KEY": "", "ANTHROPIC_MODEL": "claude-haiku-5-5", "DIGEST_MODEL": "claude-haiku-5-5",
    "GEMINI_API_KEY": "", "GEMINI_MODEL": "", "OPENAI_API_KEY": "", "OPENAI_MODEL": "",
    "SENTIMENT_PROVIDER": "anthropic", "OVERLAY_PROVIDERS": "anthropic,gemini,openai",
    "SHOW_PRICES": "0", "SHOW_RESEARCH_VERDICTS": "0", "SHARE_RESEARCH_WITH_FAMILY": "0",
    "PRIVATE_DOMAIN": "", "PRIVATE_ALLOWED_NETS": "",
    "SCAN_UNIVERSE_SIZE": "500", "SCAN_MIN_PRICE": "20", "SCAN_MIN_VALUE_CR": "5", "RECO_TOP_N": "10",
    "RECO_MIN_SCORE": "45", "RECO_PROVIDERS": "", "INTRADAY_TOP_N": "8", "INTRADAY_MIN_SCORE": "40",
    "SHORT_TOP_N": "5", "SHORT_MIN_VALUE_CR": "25", "ROLLING_TOP_N": "3",
    "BROKERAGE_MIS_PER_ORDER": "20", "BROKERAGE_BTST_PER_ORDER": "20", "CHARTINK_TOP_N": "0",
    "IR_COMPANIES": "50", "IR_DOCS_PER_DAY": "60", "IR_PROVIDERS": "anthropic,gemini,openai",
}
# Only from kamao.env / the environment, never carried over from old generated files: earlier versions
# wrote a localhost-only allowlist there, which would lock everyone out of the app now served on 443.
NOT_FROM_EXISTING = {"PRIVATE_ALLOWED_NETS", "PRIVATE_DOMAIN"}   # PRIVATE_DOMAIN follows DOMAIN unless set
PUBLIC = ["COMPOSE_PROJECT_NAME", "ENV", "DOMAIN", "PRIVATE_DOMAIN", "SITE_NAME", "CONTACT_EMAIL", "POSTGRES_PASSWORD", "SECRET_KEY",
          "MFA_KEY", "COOKIE_SECURE", "ANTHROPIC_API_KEY", "DIGEST_MODEL", "SHOW_PRICES", "SHOW_RESEARCH_VERDICTS"]
PRIVATE = ["KITE_API_KEY", "KITE_API_SECRET", "KITE_TOKEN_KEY", "KITE_ALLOW_ORDERS", "DHAN_ALLOW_ORDERS", "KITE_WATCHLIST", "BENCHMARK",
           "PRIVATE_SECRET_KEY", "PRIVATE_HOST", "PRIVATE_ALLOWED_NETS", "SHARE_RESEARCH_WITH_FAMILY",
           "DATABASE_URL", "READONLY_DB_PASSWORD", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "GEMINI_API_KEY",
           "GEMINI_MODEL", "OPENAI_API_KEY", "OPENAI_MODEL", "SENTIMENT_PROVIDER", "OVERLAY_PROVIDERS",
           "PRIVATE_PUBLIC_URL", "PRIVATE_COOKIE_SECURE", "SCAN_UNIVERSE_SIZE", "SCAN_MIN_PRICE", "SCAN_MIN_VALUE_CR",
           "RECO_TOP_N", "RECO_MIN_SCORE", "RECO_PROVIDERS", "CHARTINK_WEBHOOK_SECRET", "INTRADAY_TOP_N",
           "INTRADAY_MIN_SCORE", "SHORT_TOP_N", "SHORT_MIN_VALUE_CR",
           "ROLLING_TOP_N", "BROKERAGE_MIS_PER_ORDER", "BROKERAGE_BTST_PER_ORDER",
           "CHARTINK_TOP_N", "IR_COMPANIES", "IR_DOCS_PER_DAY", "IR_PROVIDERS", "SITE_NAME", "CONTACT_EMAIL"]


class ConfigError(SystemExit):
    pass


def parse(path: Path, strict: bool = False) -> dict:
    """KEY=value lines. Unquoted values lose a trailing ' # comment'. strict (your kamao.env): a key set twice
    with different values, or several settings on one line, stops the install with a clear message instead
    of silently using the last one (e.g. KITE_ALLOW_ORDERS=1 near the top, the template's =0 further down)."""
    out, seen, errs = {}, {}, []
    if path and path.exists():
        for n, line in enumerate(path.read_text().splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            else:
                v = re.sub(r"\s+#.*$", "", v)
                if strict and re.search(r"\s[A-Z][A-Z0-9_]{2,}=", v):
                    errs.append(f"line {n}: put each setting on its own line ({line[:60]})")
            if strict and k in out and out[k] != v:
                errs.append(f"{k} is set twice (line {seen[k]}: {out[k]!r}, line {n}: {v!r}); keep only one")
            out[k], seen[k] = v, n
    if errs:
        raise ConfigError(f"Problems in {path}:\n  - " + "\n  - ".join(errs))
    return out


def gen(key: str) -> str:
    if key in FERNET:
        return base64.urlsafe_b64encode(os.urandom(32)).decode()
    return secrets.token_urlsafe(36)                       # 48 chars, URL/SQL/env safe


def validate(v: dict) -> list[str]:
    errs = []
    for k, val in v.items():
        if "\n" in val or "\r" in val:
            errs.append(f"{k}: must be a single line")
    for k in ("SCAN_UNIVERSE_SIZE", "SCAN_MIN_PRICE", "SCAN_MIN_VALUE_CR", "RECO_TOP_N", "RECO_MIN_SCORE",
              "INTRADAY_TOP_N", "INTRADAY_MIN_SCORE", "SHORT_TOP_N", "SHORT_MIN_VALUE_CR", "ROLLING_TOP_N",
              "CHARTINK_TOP_N", "IR_COMPANIES", "IR_DOCS_PER_DAY"):
        if not re.fullmatch(r"\d+(\.\d+)?", v[k]):
            errs.append(f"{k} must be a number")
    for k in ("BROKERAGE_MIS_PER_ORDER", "BROKERAGE_BTST_PER_ORDER"):
        if not re.fullmatch(r"\d+(\.\d+)?|zerodha", v[k]):
            errs.append(f"{k} must be rupees per order (e.g. 20) or 'zerodha'")
    for k in ("KITE_ALLOW_ORDERS", "DHAN_ALLOW_ORDERS"):
        if v[k] not in ("0", "1"):
            errs.append(f"{k} must be 0 or 1")
    if v["CONTACT_EMAIL"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v["CONTACT_EMAIL"]):
        errs.append("CONTACT_EMAIL doesn't look like an email address")
    if v["KAMAO_ADMIN_EMAIL"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v["KAMAO_ADMIN_EMAIL"]):
        errs.append("KAMAO_ADMIN_EMAIL doesn't look like an email address")
    if v["KAMAO_BACKUP_AGE_RECIPIENT"] and not re.fullmatch(r"age1[0-9a-z]{58}", v["KAMAO_BACKUP_AGE_RECIPIENT"]):
        errs.append("KAMAO_BACKUP_AGE_RECIPIENT must be an age public key (age1...); run age-keygen on your laptop")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", v["DOMAIN"]):
        errs.append(f"DOMAIN has invalid characters: {v['DOMAIN']!r}")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", v["PRIVATE_DOMAIN"]):
        errs.append(f"PRIVATE_DOMAIN has invalid characters: {v['PRIVATE_DOMAIN']!r}")
    elif v["PRIVATE_DOMAIN"].lower() == v["DOMAIN"].lower():
        errs.append("PRIVATE_DOMAIN must differ from DOMAIN (e.g. app." + v["DOMAIN"] + ")")
    for n in filter(None, (x.strip() for x in v["PRIVATE_ALLOWED_NETS"].split(","))):
        try:
            ipaddress.ip_network(n, strict=False)
        except ValueError:
            errs.append(f"PRIVATE_ALLOWED_NETS: {n!r} is not an IP or CIDR (e.g. 203.0.113.0/24)")
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{2,31}", v["KAMAO_ADMIN_USER"]):
        errs.append("KAMAO_ADMIN_USER: 3-32 chars, lowercase letters, digits, . _ -")
    for k in FERNET:
        try:
            if len(base64.urlsafe_b64decode(v[k].encode())) != 32:
                raise ValueError
        except Exception:
            errs.append(f"{k} is not a valid Fernet key")
    for k in ("SECRET_KEY", "PRIVATE_SECRET_KEY"):
        if len(v[k]) < 32:
            errs.append(f"{k} must be 32+ characters")
    return errs


def write(path: Path, keys: list[str], values: dict, header: str):
    body = header + "".join(f"{k}={values.get(k, '')}\n" for k in keys)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.chmod(path, 0o600)


def render(repo: Path, config: Path | None, ip: str, environ: dict) -> dict:
    existing = {**parse(repo / ".env"), **parse(repo / ".env.private")}
    cfg = parse(config, strict=True) if config else {}
    v = {}
    for k, d in DEFAULTS.items():
        old = None if k in NOT_FROM_EXISTING else existing.get(k)
        v[k] = next((x for x in (environ.get(k), cfg.get(k), old) if x), d)
    generated = []
    for k in SECRETS:
        v[k] = next((x for x in (existing.get(k), cfg.get(k), environ.get(k)) if x), "")
        if not v[k]:
            v[k], _ = gen(k), generated.append(k)
    v["KAMAO_ADMIN_EMAIL"] = (v["KAMAO_ADMIN_EMAIL"] or v["CONTACT_EMAIL"]).strip().lower()
    if not v["DOMAIN"]:
        v["DOMAIN"] = f"{ip.replace('.', '-')}.sslip.io" if ip else "localhost"
    v["PRIVATE_DOMAIN"] = (v["PRIVATE_DOMAIN"] or f"app.{v['DOMAIN']}").strip().lower()
    v.update(COMPOSE_PROJECT_NAME="kamao", ENV="prod", COOKIE_SECURE="1",
             # The private app sits on the Docker network (port not published); Caddy serves it on 443.
             PRIVATE_HOST="0.0.0.0",
             PRIVATE_PUBLIC_URL=f"https://{v['PRIVATE_DOMAIN']}", PRIVATE_COOKIE_SECURE="1",
             DATABASE_URL=f"postgresql+psycopg://kamao_ro:{v['READONLY_DB_PASSWORD']}@db:5432/invplat")
    errs = validate(v)
    if errs:
        raise SystemExit("Settings problems:\n  - " + "\n  - ".join(errs))
    note = "# Generated by deploy/render_env.py — edit kamao.env and re-run deploy/install.sh instead.\n"
    write(repo / ".env", PUBLIC, v, note + "# PUBLIC site + worker. No Kite or research secrets here.\n")
    write(repo / ".env.private", PRIVATE, v, note + "# PRIVATE research + trading. Never share.\n")
    return {"domain": v["DOMAIN"], "admin_user": v["KAMAO_ADMIN_USER"],
            "site_admin_email": v["KAMAO_ADMIN_EMAIL"],
            "backup_encrypted": bool(v["KAMAO_BACKUP_AGE_RECIPIENT"]), "private_url": v["PRIVATE_PUBLIC_URL"],
            "private_domain": v["PRIVATE_DOMAIN"], "generated": generated,
            "readonly_password": v["READONLY_DB_PASSWORD"], "kite_configured": bool(v["KITE_API_KEY"]),
            "orders": {"zerodha": v["KITE_ALLOW_ORDERS"] == "1", "dhan": v["DHAN_ALLOW_ORDERS"] == "1"},
            "ai": [p for p in ("ANTHROPIC", "GEMINI", "OPENAI") if v[f"{p}_API_KEY"]]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--config", type=Path)
    ap.add_argument("--ip", default="")
    a = ap.parse_args(argv)
    out = render(a.repo, a.config, a.ip, dict(os.environ))
    json.dump(out, sys.stdout)


if __name__ == "__main__":
    main()
