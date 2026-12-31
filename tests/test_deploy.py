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
    out = render_env.render(repo, cfg, "203.0.113.10", {})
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
    assert priv["PRIVATE_HOST"] == "0.0.0.0" and priv["PRIVATE_ALLOWED_NETS"] == ""     # inside Docker, not published
    assert pub["PRIVATE_DOMAIN"] == "app.203-0-113-10.sslip.io"                         # Caddy needs it
    assert priv["PRIVATE_PUBLIC_URL"] == "https://app.203-0-113-10.sslip.io" and priv["PRIVATE_COOKIE_SECURE"] == "1"
    assert priv["DATABASE_URL"].startswith("postgresql+psycopg://kamao_ro:") and "@db:5432/" in priv["DATABASE_URL"]
    assert priv["BENCHMARK"] == "NIFTY 50" and priv["KITE_ALLOW_ORDERS"] == "0"
    assert set(out["generated"]) == set(render_env.SECRETS) and out["ai"] == ["ANTHROPIC"]


def test_rerun_keeps_secrets_but_applies_new_settings(repo):
    render_env.render(repo, None, "198.51.100.7", {})
    first = {**parse(repo / ".env"), **parse(repo / ".env.private")}
    out = render_env.render(repo, None, "198.51.100.7", {"SITE_NAME": "Kamao Research", "SECRET_KEY": "x" * 40,
                                                          "DOMAIN": "trade.digitrust.asia"})
    second = {**parse(repo / ".env"), **parse(repo / ".env.private")}
    for k in render_env.SECRETS:
        assert first[k] == second[k], k                                  # never rotated by a re-run
    assert out["generated"] == []
    assert second["SITE_NAME"] == "Kamao Research"
    assert second["PRIVATE_DOMAIN"] == "app.trade.digitrust.asia"
    assert out["private_url"] == "https://app.trade.digitrust.asia" == second["PRIVATE_PUBLIC_URL"]


def test_old_localhost_allowlist_is_not_carried_over(repo):
    """Earlier installs wrote a localhost/Tailscale-only allowlist; served on 443 that would lock everyone out."""
    (repo / ".env.private").write_text("PRIVATE_ALLOWED_NETS=127.0.0.1/32,::1/128\nPRIVATE_SECRET_KEY=" + "p" * 40 + "\n")
    render_env.render(repo, None, "198.51.100.7", {})
    assert parse(repo / ".env.private")["PRIVATE_ALLOWED_NETS"] == ""
    cfg = repo / "kamao.env"
    cfg.write_text("PRIVATE_ALLOWED_NETS=203.0.113.0/24, 2001:db8::/32\nPRIVATE_DOMAIN=Kamao.Example.com\n")
    render_env.render(repo, cfg, "198.51.100.7", {})
    priv = parse(repo / ".env.private")
    assert priv["PRIVATE_ALLOWED_NETS"] == "203.0.113.0/24, 2001:db8::/32"
    assert priv["PRIVATE_PUBLIC_URL"] == "https://kamao.example.com"


@pytest.mark.parametrize("bad, msg", [({"KITE_ALLOW_ORDERS": "2"}, "KITE_ALLOW_ORDERS"),
                                      ({"CONTACT_EMAIL": "not-an-email"}, "CONTACT_EMAIL"),
                                      ({"DOMAIN": "evil.com;rm -rf /"}, "DOMAIN"),
                                      ({"KAMAO_ADMIN_USER": "Root User"}, "KAMAO_ADMIN_USER"),
                                      ({"KAMAO_ADMIN_EMAIL": "admin at kamao"}, "KAMAO_ADMIN_EMAIL"),
                                      ({"KAMAO_BACKUP_AGE_RECIPIENT": "ssh-rsa AAAA"}, "KAMAO_BACKUP_AGE_RECIPIENT"),
                                      ({"SITE_NAME": "two\nlines"}, "single line")])
def test_validation(repo, bad, msg):
    with pytest.raises(SystemExit, match=msg):
        render_env.render(repo, None, "203.0.113.10", bad)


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
    out = render_env.render(repo, None, "203.0.113.10",
                            {"CONTACT_EMAIL": "grievance@kamao.in", "KAMAO_ADMIN_EMAIL": "Owner@Kamao.in"})
    assert out["site_admin_email"] == "owner@kamao.in"
    assert "KAMAO_ADMIN_EMAIL" not in parse(repo / ".env") and "KAMAO_ADMIN_EMAIL" not in parse(repo / ".env.private")
    assert render_env.render(repo, None, "203.0.113.10", {})["site_admin_email"] == "grievance@kamao.in"


def test_installer_creates_site_admin_before_private_admin():
    sh = (ROOT / "deploy/install.sh").read_text()
    body = sh[sh.index("\nmain() {"):]
    assert body.index("site_admin") < body.index("private_admin") and "start_services" in body
    assert "invplat.cli invite \"$email\" --admin" in sh              # invitation link, no password to pass around
    assert 'grep -q "^Site admin" "$CREDS"' in sh                      # re-runs never issue a second one
    assert 'ln -sf "$KAMAO_DIR/deploy/admin.sh" /usr/local/bin/kamao-admin' in sh


def test_generated_config_passes_production_checks(repo):
    render_env.render(repo, None, "203.0.113.10", {})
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
                "PRIVATE_PORT", "KAMAO_TESTING", "KAMAO_ADMIN_PASSWORD",
                "INVITE_DAYS", "SITE_URL", "DHAN_API_BASE", "DHAN_AUTH_BASE"}   # Dhan sandbox override         # safe defaults (SITE_URL comes from DOMAIN) / set by compose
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
    assert sh.count("--password-stdin") == 1                           # private admin (site admin: invitation)
    for script in (sh, stack):
        assert "chmod 600 /var/log/kamao-install.log" in script
        assert script.index("chmod 600 /var/log/kamao-install.log") < script.index("tee -a /var/log/kamao-install.log")
    assert 'install -m 600 "$fd" "$CREDS"' in sh


def test_backup_recipient_and_private_url_handling(repo):
    pub = "age1" + "q" * 58
    out = render_env.render(repo, None, "203.0.113.10", {"KAMAO_BACKUP_AGE_RECIPIENT": pub})
    assert out["backup_encrypted"] is True
    pub_env, priv_env = parse(repo / ".env"), parse(repo / ".env.private")
    assert "KAMAO_BACKUP_AGE_RECIPIENT" not in pub_env and "KAMAO_BACKUP_AGE_RECIPIENT" not in priv_env
    assert priv_env["PRIVATE_PUBLIC_URL"] == "https://app.203-0-113-10.sslip.io"
    for bad, msg in (({"PRIVATE_DOMAIN": "203-0-113-10.sslip.io"}, "must differ"),
                     ({"PRIVATE_DOMAIN": "app.x;rm"}, "PRIVATE_DOMAIN"),
                     ({"PRIVATE_ALLOWED_NETS": "home-wifi"}, "PRIVATE_ALLOWED_NETS")):
        with pytest.raises(SystemExit, match=msg):
            render_env.render(repo, None, "203.0.113.10", bad)


def test_private_app_only_through_caddy_on_443():
    sh = (ROOT / "deploy/install.sh").read_text()
    assert "tailscale" not in sh.lower() and "8765" not in sh.split("firewall()")[1].split("}")[0]
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "network_mode" not in compose                                     # on the Docker network
    research = compose.split("  research:")[1].split("\n\n")[0]
    assert "ports" not in research and "PRIVATE_HOST: 0.0.0.0" in research    # reachable only by Caddy
    caddy = (ROOT / "Caddyfile").read_text()
    assert "{$PRIVATE_DOMAIN} {" in caddy and "reverse_proxy research:8765" in caddy
    assert '${PRIVATE_DOMAIN:-app.localhost}' in compose


def test_installer_breakglass_wiring():
    sh = (ROOT / "deploy/install.sh").read_text()
    assert "kamao-breakglass" in sh and " age" in sh.split("apt-get install -yq ca-certificates")[1].split("\n")[0]
    bg = (ROOT / "deploy/breakglass.sh").read_text()
    assert "EUID -eq 0" in bg and "logger -t kamao-breakglass" in bg


def test_server_commands_are_executable_in_git():
    """kamao-update / kamao-breakglass are symlinks to these; without +x even root gets 'Permission denied'."""
    import subprocess
    out = subprocess.run(["git", "ls-files", "-s", "deploy", "ops"], cwd=ROOT, capture_output=True, text=True).stdout
    modes = {line.split()[-1]: line.split()[0] for line in out.splitlines()}
    for f in ("deploy/update.sh", "deploy/breakglass.sh", "deploy/install.sh", "deploy/admin.sh", "ops/backup.sh"):
        assert modes[f] == "100755", f
    sh = (ROOT / "deploy/install.sh").read_text()
    assert sh.index('chmod 755 "$KAMAO_DIR/deploy/update.sh"') < sh.index("/usr/local/bin/kamao-update")


def test_order_switch_typos_in_kamao_env_are_caught_not_silently_ignored(repo):
    example = (ROOT / "deploy/kamao.env.example").read_text()
    cfg = repo / "kamao.env"
    # added near the top while the template's KITE_ALLOW_ORDERS=0 is still further down: used to end up 0
    cfg.write_text("KITE_ALLOW_ORDERS=1\n" + example)
    with pytest.raises(SystemExit, match="KITE_ALLOW_ORDERS is set twice"):
        render_env.render(repo, cfg, "203.0.113.10", {})
    cfg.write_text(example.replace("KITE_ALLOW_ORDERS=0\nKITE_WATCHLIST=\n",
                                   "KITE_ALLOW_ORDERS=1 KITE_WATCHLIST=1\n"))
    with pytest.raises(SystemExit, match="own line"):
        render_env.render(repo, cfg, "203.0.113.10", {})
    cfg.write_text(example.replace("KITE_ALLOW_ORDERS=0", "KITE_ALLOW_ORDERS=1   # real orders on"))
    out = render_env.render(repo, cfg, "203.0.113.10", {})
    assert parse(repo / ".env.private")["KITE_ALLOW_ORDERS"] == "1" and out["orders"] == {"zerodha": True, "dhan": False}
    cfg.write_text(example.replace("KITE_ALLOW_ORDERS=0", "KITE_ALLOW_ORDERS=1") + "KITE_ALLOW_ORDERS=1\n")
    render_env.render(repo, cfg, "203.0.113.10", {})                  # the same value twice is harmless


def test_research_may_read_every_public_table_it_uses_and_no_personal_data():
    from invplat import db
    sql = "\n".join(x for x in (ROOT / "ops/readonly_grants.sql").read_text().splitlines() if not x.startswith("--"))
    granted = set(re.findall(r"\w+", re.search(r"GRANT SELECT ON (.*?) TO", sql, re.S)[1]))
    names = set()
    for p in (ROOT / "research_private").rglob("*.py"):
        for m in re.findall(r"from invplat\.db import ([^\n#]+)", p.read_text()):
            names |= {x.split(" as ")[0].strip(" ()") for x in m.split(",")}
    used = {getattr(db, n).__tablename__ for n in names if hasattr(getattr(db, n, None), "__tablename__")}
    assert {"agent_runs", "feed_docs", "deals", "shareholding"} <= used and used <= granted
    assert granted <= set(db.Base.metadata.tables)                      # one unknown name would refuse the whole grant
    assert not granted & {"users", "consents", "watchlist", "auth_attempts"}
    assert "readonly_grants.sql" in (ROOT / "deploy/install.sh").read_text()


def test_an_update_runs_the_new_installers_steps(repo, tmp_path_factory):
    """The running script is the old one; after pulling, the new one has to take over at once, not one update later."""
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                                       capture_output=True, text=True)
    git(repo, "init", "-qb", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "one")
    live = tmp_path_factory.mktemp("srv") / "kamao"
    subprocess.run(["git", "clone", "-q", str(repo), str(live)], check=True)
    sh = repo / "deploy/install.sh"
    sh.write_text(sh.read_text().replace("    render_settings\n    echo", "    render_settings\n    echo NEW-STEP\n    echo"))
    git(repo, "commit", "-qam", "two")
    env = {**os.environ, "KAMAO_DIR": str(live), "KAMAO_DRY_RUN": "1", "KAMAO_REPO": str(repo),
           "KAMAO_CONFIG": str(live / "kamao.env"), "PUBLIC_IP": "192.0.2.44", "CONTACT_EMAIL": "me@kamao.in"}
    for _ in range(2):                                                    # an update, then one with nothing new
        r = subprocess.run(["bash", str(live / "deploy/install.sh")], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.count("NEW-STEP") == 1 and json.loads(r.stdout.strip().splitlines()[-1])["domain"] == "192-0-2-44.sslip.io"
