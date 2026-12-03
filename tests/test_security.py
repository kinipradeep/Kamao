"""Security regression tests: admin MFA, sessions, throttling, URL/SSRF/XML guards, prod config."""
import datetime as dt
import html
import os
import re
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ.setdefault("DATA_DIR", str(TMP))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP / 'sec.db'}")

import pyotp  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from invplat import security as sec, settings  # noqa: E402
from invplat.db import AuthAttempt, Session, User, init_db  # noqa: E402
from invplat.web.app import app  # noqa: E402

PW = "admin password 99"


def tok(c, path):
    return re.search(r'name="token" value="([^"]+)"', c.get(path).text)[1]


def signup(c, email, pw=PW):
    """Accounts are invitation-only: an invitation is created, then accepted in the browser."""
    from invplat import invites
    _inv, raw = invites.create(email)
    return c.post(f"/invite/{raw}", data={"password": pw, "confirm": pw, "consent_account": "yes",
                                          "token": tok(c, f"/invite/{raw}")}, follow_redirects=False)


def signed_out(c, path):
    """Not signed in: the members-only gate sends the browser to the login page."""
    r = c.get(path, follow_redirects=False)
    return r.status_code == 303 and r.headers["location"].startswith("/login")


def login(c, email, pw=PW):
    return c.post("/login", data={"email": email, "password": pw, "token": tok(c, "/login")},
                  follow_redirects=False)


def make_admin(email):
    with Session() as s:
        u = s.query(User).filter_by(email=email).one()
        u.is_admin, u.session_epoch = True, (u.session_epoch or 0) + 1
        s.commit()


def secret_of(email):
    with Session() as s:
        return sec.decrypt_secret(s.query(User).filter_by(email=email).one().mfa_secret_enc)


def code_for(secret, offset_steps=0):
    step = int(dt.datetime.now(dt.timezone.utc).timestamp()) // 30 + offset_steps
    return pyotp.TOTP(secret).generate_otp(step)


@pytest.fixture(autouse=True)
def _clean_throttle():
    init_db()
    with Session() as s:
        s.query(AuthAttempt).delete()
        s.commit()


def test_admin_requires_mfa_enrolment_then_code_and_step_up():
    c = TestClient(app)
    assert signup(c, "admin@kamao.in").status_code == 303
    make_admin("admin@kamao.in")
    assert signed_out(c, "/account")               # old session revoked by epoch bump
    r = login(c, "admin@kamao.in")
    assert r.headers["location"] == "/mfa/setup"               # admin without MFA must enrol
    assert signed_out(c, "/admin")   # no session yet
    page = c.get("/mfa/setup").text
    assert "data:image/svg+xml;base64," in page
    secret = secret_of("admin@kamao.in")
    bad = c.post("/mfa/setup", data={"code": "000000", "token": tok(c, "/mfa/setup")})
    assert "didn't match" in html.unescape(bad.text)
    enrol_code = code_for(secret)
    r = c.post("/mfa/setup", data={"code": enrol_code, "token": tok(c, "/mfa/setup")})
    codes = re.findall(r'<li class="mono">([0-9a-f-]+)</li>', r.text)
    assert len(codes) == 10
    assert "Data agents" in c.get("/admin").text             # fresh MFA -> admin works

    # new device: password alone is not enough
    c2 = TestClient(app)
    r = login(c2, "admin@kamao.in")
    assert r.headers["location"] == "/login/mfa"
    assert signed_out(c2, "/admin")
    # replay of the code used at enrolment is rejected
    # (the exact code used: recomputing could cross a 30 s boundary and yield a fresh, valid code)
    r = c2.post("/login/mfa", data={"code": enrol_code, "token": tok(c2, "/login/mfa")})
    assert "didn't work" in html.unescape(r.text)
    # recovery code works exactly once
    r = c2.post("/login/mfa", data={"code": codes[0], "token": tok(c2, "/login/mfa")}, follow_redirects=False)
    assert r.status_code == 303
    assert "Data agents" in c2.get("/admin").text
    c3 = TestClient(app)
    login(c3, "admin@kamao.in")
    r = c3.post("/login/mfa", data={"code": codes[0], "token": tok(c3, "/login/mfa")})
    assert "didn't work" in html.unescape(r.text)

    # step-up: an old MFA timestamp forces re-verification for /admin
    old = settings.ADMIN_MFA_MAX_AGE_H
    settings.ADMIN_MFA_MAX_AGE_H = 0
    try:
        r = c2.get("/admin", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login/mfa"
    finally:
        settings.ADMIN_MFA_MAX_AGE_H = old


def test_mfa_is_throttled():
    c = TestClient(app)
    signup(c, "brute@kamao.in")
    c.get("/mfa/setup")
    secret = secret_of("brute@kamao.in")
    c.post("/mfa/setup", data={"code": code_for(secret), "token": tok(c, "/mfa/setup")})
    c2 = TestClient(app)
    login(c2, "brute@kamao.in")
    for _ in range(6):
        c2.post("/login/mfa", data={"code": "123456", "token": tok(c2, "/login/mfa")})
    r = c2.post("/login/mfa", data={"code": code_for(secret, 1), "token": tok(c2, "/login/mfa")})
    assert r.status_code == 429


def test_regular_user_mfa_optional_and_disable_needs_code():
    c = TestClient(app)
    signup(c, "user@kamao.in")
    assert login(TestClient(app), "user@kamao.in").headers["location"] == "/"   # no MFA by default
    c.get("/mfa/setup")
    secret = secret_of("user@kamao.in")
    c.post("/mfa/setup", data={"code": code_for(secret), "token": tok(c, "/mfa/setup")})
    assert c.post("/mfa/disable", data={"code": "000000", "token": tok(c, "/account")}).status_code == 400
    r = c.post("/mfa/disable", data={"code": code_for(secret, 1), "token": tok(c, "/account")},
               follow_redirects=False)
    assert r.status_code == 303


def test_login_throttle_and_logout_everywhere():
    c = TestClient(app)
    signup(c, "victim@kamao.in")
    for _ in range(8):
        login(TestClient(app), "victim@kamao.in", "wrong password!!")
    assert login(TestClient(app), "victim@kamao.in").status_code == 429
    with Session() as s:
        s.query(AuthAttempt).delete()
        s.commit()
    a, b = TestClient(app), TestClient(app)
    login(a, "victim@kamao.in")
    login(b, "victim@kamao.in")
    a.post("/account/logout-everywhere", data={"token": tok(a, "/account")})
    assert signed_out(b, "/account")                # other device's cookie is dead


def test_long_password_rejected_not_500():
    c = TestClient(app)
    r = signup(c, "long@kamao.in", pw="x" * 100)
    assert r.status_code == 200 and "at most 72 bytes" in r.text
    assert login(TestClient(app), "nobody@kamao.in", "y" * 100).status_code == 200


def test_open_redirect_blocked():
    assert sec.safe_next("//evil.com") == "/" and sec.safe_next("https://evil.com") == "/"
    assert sec.safe_next("/admin") == "/admin"


def test_scraped_links_cannot_be_javascript():
    assert sec.safe_url("javascript:alert(1)") is None
    assert sec.safe_url("data:text/html,hi") is None
    assert sec.safe_url("https://nsearchives.nseindia.com/a.pdf")


def test_ssrf_guards():
    from invplat import fetch
    from invplat.agents.digest import attachment_allowed
    assert not sec.is_public_host("127.0.0.1") and not sec.is_public_host("169.254.169.254")
    assert not sec.is_public_host("10.0.0.5") and not sec.is_public_host("localhost")
    with pytest.raises(fetch.Blocked):
        fetch.get("http://169.254.169.254/latest/meta-data/", check_robots=False)
    with pytest.raises(fetch.Blocked):
        fetch.get("file:///etc/passwd", check_robots=False)
    assert not attachment_allowed("https://evil.example/x.pdf")
    assert not attachment_allowed("http://nsearchives.nseindia.com/x.pdf")       # https only
    assert attachment_allowed("https://nsearchives.nseindia.com/corporate/x.pdf")


def test_xbrl_parser_rejects_entity_bombs():
    from defusedxml import EntitiesForbidden
    from invplat.agents.fundamentals import parse_xbrl
    bomb = """<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;">]><x>&b;</x>"""
    with pytest.raises(EntitiesForbidden):
        parse_xbrl(bomb)


def test_security_headers_present():
    r = TestClient(app).get("/")
    assert r.headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert TestClient(app).get("/login").headers["Cache-Control"] == "no-store"


def test_prod_refuses_unsafe_config(monkeypatch):
    monkeypatch.setattr(settings, "ENV", "prod")
    monkeypatch.setattr(settings, "SECRET_KEY", "dev-only-change-me")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        settings.check_production_config()
    monkeypatch.setattr(settings, "SECRET_KEY", "x" * 40)
    monkeypatch.setattr(settings, "MFA_KEY", "")
    with pytest.raises(RuntimeError, match="MFA_KEY"):
        settings.check_production_config()


def test_mfa_secret_encrypted_at_rest():
    c = TestClient(app)
    signup(c, "enc@kamao.in")
    c.get("/mfa/setup")
    with Session() as s:
        stored = s.query(User).filter_by(email="enc@kamao.in").one().mfa_secret_enc
    assert secret_of("enc@kamao.in") not in stored


def test_installer_created_admin_enrols_authenticator_at_first_login(monkeypatch):
    """`invplat.cli create-admin` (run by deploy/install.sh): admin exists from install, has no
    second factor yet, and the first sign-in forces authenticator setup before /admin opens."""
    from invplat import cli
    from invplat.db import Consent
    monkeypatch.setenv("KAMAO_ADMIN_PASSWORD", "installer generated pw 1")
    cli.main(["create-admin", "Owner@Kamao.in"])
    assert "KAMAO_ADMIN_PASSWORD" not in os.environ                  # not left lying in the environment
    with Session() as s:
        u = s.query(User).filter_by(email="owner@kamao.in").one()
        assert u.is_admin and not u.mfa_enabled and u.mfa_secret_enc is None
        purposes = {(c.purpose, c.granted, c.notice_version) for c in s.query(Consent).filter_by(user_id=u.id)}
    assert purposes == {("account", True, settings.NOTICE_VERSION), ("email_alerts", False, settings.NOTICE_VERSION)}

    c = TestClient(app)
    r = login(c, "owner@kamao.in", "installer generated pw 1")
    assert r.headers["location"] == "/mfa/setup"                       # first login -> authenticator setup
    assert signed_out(c, "/admin")  # nothing admin before enrolment
    assert "data:image/svg+xml;base64," in c.get("/mfa/setup").text
    r = c.post("/mfa/setup", data={"code": code_for(secret_of("owner@kamao.in")), "token": tok(c, "/mfa/setup")})
    assert len(re.findall(r'<li class="mono">([0-9a-f-]+)</li>', r.text)) == 10
    # the generated password (kept in /root/kamao-credentials.txt) is one-time: change it before anything else
    assert c.get("/admin", follow_redirects=False).headers["location"] == "/password"
    assert c.get("/account", follow_redirects=False).headers["location"] == "/password"
    assert "Choose your own password" in c.get("/password").text
    bad = c.post("/password", data={"current": "wrong one here", "new": "my own password 7", "confirm": "my own password 7",
                                    "token": tok(c, "/password")})
    assert "incorrect" in bad.text
    same = c.post("/password", data={"current": "installer generated pw 1", "new": "installer generated pw 1",
                                     "confirm": "installer generated pw 1", "token": tok(c, "/password")})
    assert "different" in same.text
    r = c.post("/password", data={"current": "installer generated pw 1", "new": "my own password 7",
                                  "confirm": "my own password 7", "token": tok(c, "/password")}, follow_redirects=False)
    assert r.headers["location"] == "/admin"
    assert "Data agents" in c.get("/admin").text                     # MFA kept: no second prompt
    assert login(TestClient(app), "owner@kamao.in", "installer generated pw 1").status_code == 200   # old one dead

    # installer re-run: exit code 3, password and authenticator untouched
    monkeypatch.setenv("KAMAO_ADMIN_PASSWORD", "a different password")
    with pytest.raises(SystemExit) as e:
        cli.main(["create-admin", "owner@kamao.in"])
    assert e.value.code == cli.EXISTS
    with Session() as s:
        u = s.query(User).filter_by(email="owner@kamao.in").one()
        assert u.mfa_enabled and sec.verify_password("my own password 7", u.password_hash)


def test_password_page_needs_full_sign_in_and_stdin_create(monkeypatch):
    """Holding only the generated password (no authenticator) never reaches the password change."""
    import io
    from invplat import cli
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin generated pw 22\n"))
    cli.main(["create-admin", "stdin@kamao.in", "--password-stdin"])
    with Session() as s:
        u = s.query(User).filter_by(email="stdin@kamao.in").one()
        assert u.must_change_password and sec.verify_password("stdin generated pw 22", u.password_hash)
    c = TestClient(app)
    login(c, "stdin@kamao.in", "stdin generated pw 22")               # password OK, MFA pending
    assert c.get("/password", follow_redirects=False).headers["location"] == "/login"
    r = c.post("/password", data={"current": "stdin generated pw 22", "new": "attacker pw 12345",
                                  "confirm": "attacker pw 12345", "token": tok(c, "/login")}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    with Session() as s:
        assert sec.verify_password("stdin generated pw 22", s.query(User).filter_by(email="stdin@kamao.in").one().password_hash)


def test_create_admin_rejects_weak_password_and_promotes_existing_user(monkeypatch):
    from invplat import cli
    monkeypatch.setenv("KAMAO_ADMIN_PASSWORD", "short")
    with pytest.raises(SystemExit, match="10 characters"):
        cli.main(["create-admin", "weak@kamao.in"])
    with Session() as s:
        assert s.query(User).filter_by(email="weak@kamao.in").one_or_none() is None
    c = TestClient(app)
    signup(c, "member@kamao.in")
    monkeypatch.delenv("KAMAO_ADMIN_PASSWORD", raising=False)
    with pytest.raises(SystemExit) as e:                               # existing user: no password prompt
        cli.main(["create-admin", "member@kamao.in"])
    assert e.value.code == cli.EXISTS
    assert signed_out(c, "/account")                        # promotion revokes old sessions
    assert login(c, "member@kamao.in").headers["location"] == "/mfa/setup"


def test_root_reset_password_is_temporary(capsys):
    """Break-glass for the public site: root prints a temporary password that must be replaced."""
    from invplat import cli
    c = TestClient(app)
    signup(c, "forgot@kamao.in")
    cli.main(["reset-password", "forgot@kamao.in"])
    temp = re.search(r"Temporary password for forgot@kamao.in: (\S+)", capsys.readouterr().out)[1]
    assert signed_out(c, "/account")                        # signed out everywhere
    assert login(c, "forgot@kamao.in").status_code == 200              # old password dead
    assert login(c, "forgot@kamao.in", temp).status_code == 303
    assert c.get("/account", follow_redirects=False).headers["location"] == "/password"
