"""ops/backup.sh + ops/restore.sh with real `age` and a stub `docker` / `rclone` (no containers)."""
import io
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("age") is None, reason="age not installed")

STUB_DOCKER = r'''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$*" in
  *pg_dump*) printf 'PGDMP-fake-dump' ;;
  *pg_isready*) exit 0 ;;
  *pg_restore*) cat > "$RESTORED/db" ;;
  *"run --rm -i"*) cat > "$RESTORED/vol-$(echo "$*" | grep -o '[a-z]*data' | head -1)" ;;
  *"tar czf - -C /data"*) python3 -c "import io,tarfile,sys;b=io.BytesIO();t=tarfile.open(fileobj=b,mode='w:gz');d=b'pdf';i=tarfile.TarInfo('a.pdf');i.size=3;t.addfile(i,io.BytesIO(d));t.close();sys.stdout.buffer.write(b.getvalue())" ;;
  *"tar czf - -C /private"*) python3 -c "import io,tarfile,sys;b=io.BytesIO();t=tarfile.open(fileobj=b,mode='w:gz');d=b'db';i=tarfile.TarInfo('p.db');i.size=2;t.addfile(i,io.BytesIO(d));t.close();sys.stdout.buffer.write(b.getvalue())" ;;
esac
'''
STUB_RCLONE = '''#!/usr/bin/env bash
echo "rclone $*" >> "$CALLS"
[[ "$1" == listremotes ]] && echo "kamao-backup:"
exit 0
'''


@pytest.fixture
def site(tmp_path):
    repo = tmp_path / "kamao"
    (repo / "ops").mkdir(parents=True)
    for f in ("backup.sh", "restore.sh"):
        shutil.copy(ROOT / "ops" / f, repo / "ops" / f)
    (repo / ".env").write_text("COMPOSE_PROJECT_NAME=kamao\nMFA_KEY=public-secret\n")
    (repo / ".env.private").write_text("KITE_TOKEN_KEY=private-secret\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in (("docker", STUB_DOCKER), ("rclone", STUB_RCLONE)):
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    key = tmp_path / "kamao-backup.key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    (tmp_path / "restored").mkdir()
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "CALLS": str(tmp_path / "calls"),
           "RESTORED": str(tmp_path / "restored")}
    return repo, key, pub, env, tmp_path


def run(repo, env, *args, stdin=None):
    return subprocess.run(["bash", *args], cwd=repo, env=env, capture_output=True, text=True, input=stdin, timeout=60)


def test_encrypted_backup_includes_keys_and_only_ciphertext_leaves(site):
    repo, key, pub, env, tmp = site
    (repo / "kamao.env").write_text(f"KAMAO_BACKUP_AGE_RECIPIENT={pub}\nANTHROPIC_API_KEY=sk-secret\n")
    r = run(repo, env, "ops/backup.sh")
    assert r.returncode == 0, r.stderr
    assert "(encrypted)" in r.stdout
    files = sorted(p.name for p in (repo / "backups").iterdir())
    assert all(f.endswith(".age") for f in files) and len(files) == 4, files     # no plaintext on disk
    assert stat.S_IMODE((repo / "backups").stat().st_mode) == 0o700
    for f in (repo / "backups").iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        assert b"secret" not in f.read_bytes() and b"PGDMP" not in f.read_bytes()
    sec = next(p for p in (repo / "backups").iterdir() if p.name.startswith("secrets-"))
    plain = subprocess.run(["age", "-d", "-i", str(key), str(sec)], capture_output=True, check=True).stdout
    names = tarfile.open(fileobj=io.BytesIO(plain)).getnames()
    assert set(names) == {"kamao.env", ".env", ".env.private"}
    calls = (tmp / "calls").read_text()
    assert "rclone copy backups kamao-backup:kamao-backups --include *.age --max-age 48h" in calls


def test_unencrypted_backup_never_leaves_the_server_or_includes_keys(site):
    repo, key, pub, env, tmp = site
    (repo / "kamao.env").write_text("KAMAO_BACKUP_AGE_RECIPIENT=\n")
    r = run(repo, env, "ops/backup.sh")
    assert r.returncode == 0, r.stderr
    assert "NOT encrypted" in r.stderr and "off-site copy skipped" in r.stderr
    names = {p.name.split("-")[0] for p in (repo / "backups").iterdir()}
    assert names == {"db", "files", "private"}                                     # no secrets archive
    assert "rclone copy" not in (tmp / "calls").read_text()


def test_bad_recipient_refused(site):
    repo, key, pub, env, tmp = site
    (repo / "kamao.env").write_text("KAMAO_BACKUP_AGE_RECIPIENT=ssh-rsa AAAA\n")
    assert run(repo, env, "ops/backup.sh").returncode != 0


def test_restore_checks_then_replaces_keys_and_data(site):
    repo, key, pub, env, tmp = site
    (repo / "kamao.env").write_text(f"KAMAO_BACKUP_AGE_RECIPIENT={pub}\nORIGINAL=1\n")
    assert run(repo, env, "ops/backup.sh").returncode == 0
    date = next((repo / "backups").glob("db-*.age")).name[3:13]
    # a new install generated different keys
    (repo / ".env").write_text("COMPOSE_PROJECT_NAME=kamao\nMFA_KEY=new-install\n")
    env = {**env, "EUID_OVERRIDE": "0"}
    script = (repo / "ops/restore.sh").read_text().replace('[[ $EUID -eq 0 ]] ||', '[[ 0 -eq 0 ]] ||')
    (repo / "ops/restore_t.sh").write_text(script)
    r = run(repo, env, "ops/restore_t.sh", date)                                  # no key: refuses before changes
    assert r.returncode != 0 and "pass your age key" in r.stderr
    r = run(repo, env, "ops/restore_t.sh", date, str(key), stdin="no\n")          # cancelled: nothing changed
    assert "cancelled" in r.stdout and "new-install" in (repo / ".env").read_text()
    r = run(repo, env, "ops/restore_t.sh", date, str(key), stdin="RESTORE\n")
    assert r.returncode == 0, r.stderr
    assert "public-secret" in (repo / ".env").read_text()                         # keys back
    assert "new-install" in (repo / "pre-restore/.env").read_text()               # previous kept
    assert (tmp / "restored/db").read_bytes() == b"PGDMP-fake-dump"
    calls = (tmp / "calls").read_text()
    assert "docker volume rm kamao_pgdata" in calls and calls.index("compose down") < calls.index("volume rm")
    assert (tmp / "restored/vol-appdata").exists() and (tmp / "restored/vol-privatedata").exists()
