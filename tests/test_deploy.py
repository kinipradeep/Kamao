"""Deployment: settings rendering, secret handling, installer dry run, config coverage."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import render_env  # noqa: E402


def parse(p: Path) -> dict:
    return render_env.parse(p)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "deploy").mkdir()
    shutil.copy(ROOT / "deploy" / "kamao.env.example", tmp_path / "deploy" / "kamao.env.example")
    shutil.copy(ROOT / "deploy" / "render_env.py", tmp_path / "deploy" / "render_env.py")
    shutil.copy(ROOT / "deploy" / "install.sh", tmp_path / "deploy" / "install.sh")
    return tmp_path


def test_render_generates_split_private_files(repo):
    cfg = repo / "kamao.env"
    cfg.write_text((ROOT / "deploy/kamao.env.example").read_text()
                   .replace("CONTACT_EMAIL=", "CONTACT_EMAIL=me@kamao.in")
                   .replace("KITE_API_KEY=", "KITE_API_KEY=kk")
                   .replace("KITE_API_SECRET=", "KITE_API_SECRET=ss")
                   .replace("ANTHROPIC_API_KEY=", "ANTHROPIC_API_KEY=ak"))
    out = render_env.render(repo, cfg, "203.0.113.10", False, {})
    pub, priv = parse(repo / ".env"), parse(repo / ".env.private")
    for f in (repo / ".env", repo / ".env.private"):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert pub["DOMAIN"] == "203-0-113-10.sslip.io" and pub["ENV"] == "prod" and pub["COOKIE_SECURE"] == "1"
    for k in ("KITE_API_SECRET", "KITE_TOKEN_KEY", "PRIVATE_SECRET_KEY", "GEMINI_API_KEY", "READONLY_DB_PASSWORD"):
        assert k not in pub                                            # public containers never see these
    assert "SECRET_KEY" not in priv and "POSTGRES_PASSWORD" not in priv
    Fernet(pub["MFA_KEY"].encode())
    Fernet(priv["KITE_TOKEN_KEY"].encode())
    assert len(pub["SECRET_KEY"]) >= 32 and len(priv["PRIVATE_SECRET_KEY"]) >= 32
    assert priv["PRIVATE_HOST"] == "127.0.0.1" and "100.64" not in priv["PRIVATE_ALLOWED_NETS"]
    assert priv["DATABASE_URL"].startswith("postgresql+psycopg://kamao_ro:") and "@127.0.0.1:5432/" in priv["DATABASE_URL"]
    assert priv["BENCHMARK"] == "NIFTY 50" and priv["KITE_ALLOW_ORDERS"] == "0"
    assert set(out["generated"]) == set(render_env.SECRETS) and out["ai"] == ["ANTHROPIC"]


def test_rerun_keeps_secrets_but_applies_new_settings(repo):
    render_env.render(repo, None, "198.51.100.7", False, {})
    first = {**parse(repo / ".env"), **parse(repo / ".env.private")}
    out = render_env.render(repo, None, "198.51.100.7", True, {"SITE_NAME": "Kamao Research", "SECRET_KEY": "x" * 40},
                            "https://kamao.tail1234.ts.net:8443")
    second = {**parse(repo / ".env"), **parse(repo / ".env.private")}
    for k in render_env.SECRETS:
        assert first[k] == second[k], k                                  # never rotated by a re-run
    assert out["generated"] == []
    assert second["SITE_NAME"] == "Kamao Research"
    assert second["PRIVATE_HOST"] == "127.0.0.1"                         # behind tailscale serve, never 0.0.0.0
    assert "100.64.0.0/10" in second["PRIVATE_ALLOWED_NETS"] and "fd7a:115c:a1e0::/48" in second["PRIVATE_ALLOWED_NETS"]
    assert second["PRIVATE_PUBLIC_URL"] == "https://kamao.tail1234.ts.net:8443" and out["private_url"]


@pytest.mark.parametrize("bad, msg", [({"KITE_ALLOW_ORDERS": "2"}, "KITE_ALLOW_ORDERS"),
                                      ({"CONTACT_EMAIL": "not-an-email"}, "CONTACT_EMAIL"),
                                      ({"DOMAIN": "evil.com;rm -rf /"}, "DOMAIN"),
                                      ({"KAMAO_ADMIN_USER": "Root User"}, "KAMAO_ADMIN_USER"),
                                      ({"KAMAO_ADMIN_EMAIL": "admin at kamao"}, "KAMAO_ADMIN_EMAIL"),
                                      ({"KAMAO_BACKUP_AGE_RECIPIENT": "ssh-rsa AAAA"}, "KAMAO_BACKUP_AGE_RECIPIENT"),
                                      ({"SITE_NAME": "two\nlines"}, "single line")])
def test_validation(repo, bad, msg):
    with pytest.raises(SystemExit, match=msg):
        render_env.render(repo, None, "203.0.113.10", False, bad)


def test_installer_dry_run(repo):
    env = {**os.environ, "KAMAO_DIR": str(repo), "KAMAO_DRY_RUN": "1", "KAMAO_SKIP_CLONE": "1",
           "KAMAO_CONFIG": str(repo / "kamao.env"), "PUBLIC_IP": "192.0.2.44", "CONTACT_EMAIL": "me@kamao.in"}
    r = subprocess.run(["bash", str(repo / "deploy/install.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["domain"] == "192-0-2-44.sslip.io"
    assert (repo / "kamao.env").exists() and stat.S_IMODE((repo / "kamao.env").stat().st_mode) == 0o600
    assert parse(repo / ".env")["CONTACT_EMAIL"] == "me@kamao.in"
    assert out["site_admin_email"] == "me@kamao.in"                    # site admin defaults to the contact email


def test_site_admin_email_override_and_not_in_container_env(repo):
    out = render_env.render(repo, None, "203.0.113.10", False,
                            {"CONTACT_EMAIL": "grievance@kamao.in", "KAMAO_ADMIN_EMAIL": "Owner@Kamao.in"})
    assert out["site_admin_email"] == "owner@kamao.in"
    assert "KAMAO_ADMIN_EMAIL" not in parse(repo / ".env") and "KAMAO_ADMIN_EMAIL" not in parse(repo / ".env.private")
    assert render_env.render(repo, None, "203.0.113.10", False, {})["site_admin_email"] == "grievance@kamao.in"


def test_installer_creates_site_admin_before_private_admin():
    sh = (ROOT / "deploy/install.sh").read_text()
    body = sh[sh.index("\nmain() {"):]
    assert body.index("site_admin") < body.index("private_admin") and "start_services" in body
    assert "invplat.cli create-admin" in sh and "--password-stdin" in sh
    assert 'grep -q "^Site admin:" "$CREDS"' in sh                     # re-runs never reset the password


def test_generated_config_passes_production_checks(repo):
    render_env.render(repo, None, "203.0.113.10", False, {})
    env = {**os.environ, **parse(repo / ".env"), "DATA_DIR": str(repo / "data"),
           "DATABASE_URL": f"sqlite:///{repo / 'x.db'}"}
    code = "from invplat import settings; settings.check_production_config(); print('ok')"
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True)
    assert r.stdout.strip() == "ok", r.stderr


def test_every_setting_the_code_reads_is_rendered_or_optional():
    keys = set()
    for p in list((ROOT / "invplat").rglob("*.py")) + list((ROOT / "research_private").rglob("*.py")):
        keys |= set(re.findall(r'(?:getenv|_env)\("([A-Z_]+)"', p.read_text()))
    keys |= {f"{p}_{s}" for p in ("ANTHROPIC", "GEMINI", "OPENAI") for s in ("API_KEY", "MODEL")}
    optional = {"CLAUDE_MODEL", "STOCKAGENT_DATA", "NEWS_FEEDS", "FETCH_MIN_INTERVAL", "USER_AGENT", "MAX_ATTACHMENT_MB",
                "ATTACHMENT_HOSTS", "ADMIN_MFA_MAX_AGE_H", "DATA_DIR", "PRIVATE_DATA_DIR", "PRIVATE_DATABASE_URL",
                "PRIVATE_PORT", "KAMAO_TESTING", "KAMAO_ADMIN_PASSWORD"}         # safe defaults / set by compose
    rendered = set(render_env.PUBLIC) | set(render_env.PRIVATE)
    missing = keys - rendered - optional
    assert not missing, f"settings read by code but not written by the installer: {sorted(missing)}"


def test_compose_variables_come_from_public_env():
    compose = (ROOT / "docker-compose.yml").read_text()
    used = set(re.findall(r"\$\{([A-Z_]+)\}", compose))
    assert used <= set(render_env.PUBLIC), used - set(render_env.PUBLIC)
    assert "env_file: .env.private" in compose
    web = compose.split("  web:")[1].split("\n  worker:")[0]
    assert ".env.private" not in web


def test_secrets_never_copied_into_images():
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    for pattern in (".env", ".env.*", "kamao.env", "backups/", "private_data/", "data/"):
        assert pattern in ignore, pattern
    assert "COPY . ." in (ROOT / "Dockerfile").read_text()               # whole-context copy => ignore file matters


def test_installer_keeps_passwords_out_of_logs_and_process_list():
    sh = (ROOT / "deploy/install.sh").read_text()
    stack = (ROOT / "deploy/linode-stackscript.sh").read_text()
    assert 'cat "$CREDS"' not in sh                                    # output is tee'd into the install log
    assert "KAMAO_ADMIN_PASSWORD" not in sh                            # not via -e / env (visible in ps, inspect)
    assert sh.count("--password-stdin") == 2                           # site + private admins
    for script in (sh, stack):
        assert "chmod 600 /var/log/kamao-install.log" in script
        assert script.index("chmod 600 /var/log/kamao-install.log") < script.index("tee -a /var/log/kamao-install.log")
    assert 'install -m 600 "$fd" "$CREDS"' in sh


def test_backup_recipient_and_private_url_handling(repo):
    pub = "age1" + "q" * 58
    out = render_env.render(repo, None, "203.0.113.10", False, {"KAMAO_BACKUP_AGE_RECIPIENT": pub},
                            "https://kamao.tail1234.ts.net:8443")
    assert out["backup_encrypted"] is True
    pub_env, priv_env = parse(repo / ".env"), parse(repo / ".env.private")
    assert "KAMAO_BACKUP_AGE_RECIPIENT" not in pub_env and "KAMAO_BACKUP_AGE_RECIPIENT" not in priv_env
    assert priv_env["PRIVATE_PUBLIC_URL"] == ""                          # no Tailscale -> no phone URL
    with pytest.raises(SystemExit, match="PRIVATE_PUBLIC_URL"):
        render_env.render(repo, None, "203.0.113.10", True, {}, "http://kamao.ts.net:8443")


def test_installer_tailscale_https_and_breakglass_wiring():
    sh = (ROOT / "deploy/install.sh").read_text()
    assert "tailscale serve --bg --https=8443 http://127.0.0.1:8765" in sh and "timeout 45 tailscale serve" in sh
    assert "port 8765" not in sh.split("firewall()")[1].split("}")[0]          # private port never opened
    assert "kamao-breakglass" in sh and " age" in sh.split("apt-get install -yq ca-certificates")[1].split("\n")[0]
    bg = (ROOT / "deploy/breakglass.sh").read_text()
    assert "EUID -eq 0" in bg and "logger -t kamao-breakglass" in bg
