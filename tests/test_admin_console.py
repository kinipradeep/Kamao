"""Admin console: invitations, per-person actions with lock-out protection, agent runs, activity log,
and the server-side command (invplat.cli / kamao-admin)."""
import datetime as dt
import os
import re
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ.setdefault("DATA_DIR", str(TMP))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP / 'admin.db'}")

import pyotp  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from invplat import cli, invites, security as sec  # noqa: E402
from invplat.db import AdminAudit, AuthAttempt, Session, User, init_db  # noqa: E402
from invplat.web import app as webapp  # noqa: E402

app = webapp.app
PW = "a strong password 1"


def tok(c, path):
    return re.search(r'name="token" value="([^"]+)"', c.get(path).text)[1]


def accept(c, raw, pw=PW):
    return c.post(f"/invite/{raw}", data={"password": pw, "confirm": pw, "consent_account": "yes",
                                          "token": tok(c, f"/invite/{raw}")}, follow_redirects=False)


def login(c, email, pw=PW):
    return c.post("/login", data={"email": email, "password": pw, "token": tok(c, "/login")}, follow_redirects=False)


def user(email) -> User:
    with Session() as s:
        return s.query(User).filter_by(email=email).one_or_none()


@pytest.fixture(autouse=True)
def _clean_throttle():
    init_db()
    with Session() as s:
        s.query(AuthAttempt).delete()
        s.commit()


@pytest.fixture()
def admin():
    """An admin who accepted an invitation and enrolled an authenticator (fresh second factor)."""
    email = f"boss{dt.datetime.now().timestamp():.0f}{os.urandom(2).hex()}@kamao.in"
    _i, raw = invites.create(email, is_admin=True)
    c = TestClient(app)
    r = accept(c, raw)
    assert r.headers["location"] == "/mfa/setup"                  # admins enrol before anything else
    assert "data:image/svg+xml;base64," in c.get("/mfa/setup").text
    secret = sec.decrypt_secret(user(email).mfa_secret_enc)
    r = c.post("/mfa/setup", data={"code": pyotp.TOTP(secret).now(), "token": tok(c, "/mfa/setup")})
    assert "recovery" in r.text.lower()
    assert "Data agents" in c.get("/admin").text
    c.email = email
    return c


def act(c, uid, action):
    return c.post(f"/admin/people/{uid}/{action}", data={"token": tok(c, "/admin/people")})


def test_members_cannot_open_admin(admin):
    _i, raw = invites.create("member1@kamao.in")
    m = TestClient(app)
    accept(m, raw)
    assert m.get("/").status_code == 200
    r = m.get("/admin", follow_redirects=False)
    assert r.status_code in (303, 403) and "Data agents" not in r.text
    assert "Admin</a>" not in m.get("/").text and "Admin</a>" in admin.get("/").text


def test_invite_from_console_and_share_links(admin):
    r = admin.post("/admin/invites", data={"email": "Friend@Kamao.in", "name": "Friend", "role": "member", "days": "3",
                                           "token": tok(admin, "/admin/people")})
    url = re.search(r'id="invite-url" value="([^"]+)"', r.text)[1]
    assert url.startswith("http") and "/invite/" in url
    assert "wa.me/?text=" in r.text and "mailto:friend%40kamao.in" in r.text
    people = admin.get("/admin/people").text
    assert "friend@kamao.in" in people and "Open invitations" in people
    dup = admin.post("/admin/invites", data={"email": admin.email, "role": "member", "token": tok(admin, "/admin/people")})
    assert "already has an account" in dup.text
    raw = url.rsplit("/", 1)[1]
    f = TestClient(app)
    assert accept(f, raw).headers["location"] == "/"
    assert user("friend@kamao.in").invited_by == user(admin.email).id
    assert "friend@kamao.in" not in admin.get("/admin/people").text.split("<h2>People")[0]   # no longer open


def test_reset_password_disable_enable_sign_out_delete(admin):
    _i, raw = invites.create("pat@kamao.in")
    p = TestClient(app)
    accept(p, raw)
    pid = user("pat@kamao.in").id

    r = act(admin, pid, "reset_password")
    temp = re.search(r'id="secret" value="([^"]+)"', r.text)[1]
    assert p.get("/", follow_redirects=False).status_code == 303            # their sessions ended
    assert login(TestClient(app), "pat@kamao.in").status_code == 200        # old password dead
    p2 = TestClient(app)
    assert login(p2, "pat@kamao.in", temp).status_code == 303
    assert p2.get("/account", follow_redirects=False).headers["location"] == "/password"

    act(admin, pid, "disable")
    assert "incorrect" in login(TestClient(app), "pat@kamao.in", temp).text  # switched off: same generic error
    assert p2.get("/", follow_redirects=False).status_code == 303
    assert "switched off" in admin.get("/admin/people").text
    act(admin, pid, "enable")
    assert login(TestClient(app), "pat@kamao.in", temp).status_code == 303

    p3 = TestClient(app)
    login(p3, "pat@kamao.in", temp)
    act(admin, pid, "sign_out")
    assert p3.get("/password", follow_redirects=False).status_code == 303

    act(admin, pid, "make_admin")
    assert user("pat@kamao.in").is_admin
    act(admin, pid, "remove_admin")
    assert not user("pat@kamao.in").is_admin
    r = act(admin, pid, "delete")
    assert "deleted" in r.text and user("pat@kamao.in") is None
    with Session() as s:
        acts = [a.action for a in s.query(AdminAudit).filter_by(target="pat@kamao.in")]
    for a in ("invite", "invite_accepted", "reset_password", "disable", "enable", "sign_out", "make_admin",
              "remove_admin", "delete"):
        assert a in acts, a
    assert "reset password" in admin.get("/admin/activity").text


def test_admin_cannot_lock_themselves_out(admin):
    me_id = user(admin.email).id
    for action in ("disable", "remove_admin", "delete"):
        assert "can&#39;t do that to your own account" in act(admin, me_id, action).text
    u = user(admin.email)
    assert u.is_admin and not u.disabled
    assert admin.post(f"/admin/people/{me_id}/explode", data={"token": tok(admin, "/admin/people")}).status_code == 404
    assert admin.post(f"/admin/people/{me_id}/sign_out", data={}).status_code == 400      # CSRF


def test_run_agent_now(admin, monkeypatch):
    calls = []
    monkeypatch.setattr(webapp, "_agents", lambda: {"news": ("News headlines", lambda: calls.append("news") or 3)})
    r = admin.post("/admin/agents/news/run", data={"token": tok(admin, "/admin")}, follow_redirects=False)
    assert r.headers["location"] == "/admin?started=news"
    assert calls == ["news"] and "news" not in webapp._RUNNING            # background task ran and finished
    assert admin.post("/admin/agents/nope/run", data={"token": tok(admin, "/admin")}).status_code == 404
    webapp._RUNNING.add("news")
    try:
        r = admin.post("/admin/agents/news/run", data={"token": tok(admin, "/admin")}, follow_redirects=False)
        assert r.headers["location"] == "/admin?busy=news" and calls == ["news"]   # no double run
    finally:
        webapp._RUNNING.discard("news")


def test_server_command(capsys):
    cli.main(["invite", "ops@kamao.in", "--admin", "--days", "2"])
    out = capsys.readouterr().out
    assert "admin" in out and "/invite/" in out.splitlines()[-1]
    raw = out.strip().splitlines()[-1].rsplit("/", 1)[1]
    accept(TestClient(app), raw)
    with pytest.raises(SystemExit) as e:
        cli.main(["invite", "ops@kamao.in"])
    assert e.value.code == cli.EXISTS
    cli.main(["users"])
    assert "ops@kamao.in" in capsys.readouterr().out
    cli.main(["disable", "ops@kamao.in"])
    assert user("ops@kamao.in").disabled
    cli.main(["enable", "ops@kamao.in"])
    assert not user("ops@kamao.in").disabled
    with pytest.raises(SystemExit, match="No account for nobody@kamao.in"):
        cli.main(["reset-password", "nobody@kamao.in"])
    sh = (Path(__file__).parent.parent / "deploy/admin.sh").read_text()
    assert "EUID -eq 0" in sh and "docker compose exec -T web python -m invplat.cli" in sh


def test_server_set_admin_creates_then_updates(monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("too short\n"))
    with pytest.raises(SystemExit, match="at least 10"):
        cli.main(["set-admin", "chief@kamao.in"])
    monkeypatch.setattr("sys.stdin", io.StringIO("my own chosen pass 1\n"))
    cli.main(["set-admin", "Chief@Kamao.in", "--name", "Chief"])
    assert "created" in capsys.readouterr().out
    u = user("chief@kamao.in")
    assert u.is_admin and not u.must_change_password and sec.verify_password("my own chosen pass 1", u.password_hash)
    c = TestClient(app)
    assert login(c, "chief@kamao.in", "my own chosen pass 1").headers["location"] == "/mfa/setup"   # admin: enrol first
    epoch = u.session_epoch or 0
    monkeypatch.setattr("sys.stdin", io.StringIO("another chosen pass 2\n"))
    cli.main(["set-admin", "chief@kamao.in"])
    u = user("chief@kamao.in")
    assert "updated" in capsys.readouterr().out and u.session_epoch == epoch + 1
    assert sec.verify_password("another chosen pass 2", u.password_hash)
    with Session() as s:
        assert s.query(AdminAudit).filter_by(action="admin_password_set", target="chief@kamao.in").count() == 2


def test_admin_setup_script_keeps_passwords_off_disk_and_ps():
    root = Path(__file__).parent.parent
    sh = (root / "deploy/admin.sh").read_text()
    setup = sh.split("setup() {")[1].split("\ncase ")[0]
    assert "read -rsp" in sh and "</dev/tty" in sh                       # hidden typing, from the terminal
    # passwords travel on stdin only, never as arguments or files
    assert "printf '%s\\n' \"$site_pw\" | docker compose exec -T web python -m invplat.cli set-admin \"$email\"" in setup
    assert "printf '%s\\n' \"$priv_pw\" | docker compose exec -T research python -m research_private.kite set-admin \"$user\"" in setup
    assert ">" not in setup.replace(">/dev/tty", "").replace("2>/dev/null", "")   # nothing redirected to a file
    assert "unset site_pw priv_pw" in setup
    up = (root / "deploy/update.sh").read_text()
    assert "--admin" in up and "--no-admin" in up and 'bash "$KAMAO_DIR/deploy/admin.sh" setup' in up
    assert "-t 0 && -t 1" in up                                           # never prompts in scripts / cron


def test_company_list_upload(admin):
    from invplat.db import Company
    head = "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
    rows = "".join(f"UP{i:04d},Upload {i} Limited,EQ,06-OCT-2008,5,1,INE9UP{i:04d}10,5\n" for i in range(1100))
    ind = "Company Name,Industry,Symbol,Series,ISIN Code\nUpload 1,Financial Services,UP0001,EQ,INE9UP000110\n"
    send = lambda *f, t=None: admin.post("/admin/companies/upload", data={"token": t or tok(admin, "/admin")},
                                         files=[("files", (f"{i}.csv", x)) for i, x in enumerate(f)])
    assert send(head + rows, t="bad").status_code == 400
    assert "isn&#39;t NSE" in send("a,b\n1,2\n").text and "needed first" in send(ind).text
    assert "holds only 1" in send(head + rows.splitlines()[0]).text
    try:
        assert "1,1" in send(ind, head + rows).text                          # either order
        with Session() as s:
            assert s.get(Company, "INE9UP000110").industry == "Financial Services"
        assert "updated" in send(ind.replace("Financial Services", "Chemicals")).text
        with Session() as s:
            assert s.get(Company, "INE9UP000110").industry == "Chemicals"
        assert "upload companies" in admin.get("/admin/activity").text
        assert TestClient(app).post("/admin/companies/upload", follow_redirects=False).status_code in (303, 401, 403)
    finally:
        with Session() as s:
            s.query(Company).filter(Company.isin.like("INE9UP%")).delete()
            s.commit()


def test_a_silent_host_is_left_alone_for_a_while(monkeypatch):
    import requests
    from invplat import fetch, security
    calls = []

    class Dead:
        def get(self, url, **k):
            calls.append(url)
            raise requests.ReadTimeout("Read timed out.")
    monkeypatch.setattr(security, "is_public_host", lambda h: True)
    monkeypatch.setattr(fetch, "session_for", lambda h, w=None: Dead())
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    fetch._silent.clear()
    for _ in range(2):
        with pytest.raises(requests.ReadTimeout):
            fetch.get("https://dead.example/x", check_robots=False)
    with pytest.raises(fetch.Blocked, match="isn't answering"):
        fetch.get("https://dead.example/x", check_robots=False)
    assert len(calls) == 6                                                  # nothing sent the third time
    n, at = fetch._silent["dead.example"]
    fetch._silent["dead.example"] = (n, at - fetch.PAUSE - 1)
    with pytest.raises(requests.ReadTimeout):
        fetch.get("https://dead.example/x", check_robots=False)
    fetch._silent.clear()
    from research_private import coverage
    assert "NSE isn't answering" in coverage._plain("results feed: ReadTimeout: Read timed out.") and coverage._plain("odd") == "odd"
