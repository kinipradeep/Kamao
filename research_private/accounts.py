"""Private app users: one admin + close-family sub-admins, each with their own Zerodha account.

Why family only: every account places API orders from the VM's single static IP, and Zerodha/NSE
allow sharing a static IP only with immediate family (spouse, dependent children, dependent
parents). Each person needs their own Kite Connect app (API key) under the admin's developer
profile, and logs in to Zerodha themselves every day.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import hmac
import logging
import secrets
import bcrypt
import pyotp
from sqlalchemy import select
from .kite import settings as ksettings
from .kite.crypto import decrypt, encrypt
from .kite.store import AdminAudit, KiteAccount, PrivateUser, Session, init_db

log = logging.getLogger("kamao.private.accounts")
ROOT_ACTOR = "root (server CLI)"
BREAKGLASS_USER = "breakglass"
BREAKGLASS_MAX_MINUTES = 240

FAMILY_RELATIONS = {"spouse": "Spouse", "dependent_child": "Dependent child", "dependent_parent": "Dependent parent"}
_DUMMY = bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()


class NotAllowed(Exception):
    pass


def _hash(pw: str) -> str:
    if not 12 <= len(pw.encode()) <= 72:
        raise NotAllowed("Password must be 12-72 bytes")
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=12)).decode()


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _aware(x: dt.datetime | None) -> dt.datetime | None:
    return x.replace(tzinfo=dt.timezone.utc) if x is not None and x.tzinfo is None else x   # SQLite drops tz


def audit(s, actor: PrivateUser | None, action: str, target_id: int | None = None, detail: str | None = None):
    """Record an admin/recovery action in the same transaction as the change (caller commits)."""
    s.add(AdminAudit(actor_id=actor.id if actor else None, actor=actor.username if actor else ROOT_ACTOR,
                     action=action, target_user_id=target_id, detail=detail))
    log.warning("AUDIT %s by %s target=%s %s", action, actor.username if actor else ROOT_ACTOR, target_id,
                detail or "")


def recent_audit(limit: int = 50) -> list[AdminAudit]:
    with Session() as s:
        return list(s.scalars(select(AdminAudit).order_by(AdminAudit.at.desc(), AdminAudit.id.desc()).limit(limit)))


def breakglass_events_since(days: int = 7) -> list[AdminAudit]:
    """Break-glass switched on/off, or anything done by the break-glass account, in the last N days."""
    since = _utcnow() - dt.timedelta(days=days)
    with Session() as s:
        return list(s.scalars(select(AdminAudit).where(
            AdminAudit.at >= since,
            (AdminAudit.action.in_(("breakglass_on", "breakglass_off"))) | (AdminAudit.actor == BREAKGLASS_USER))
            .order_by(AdminAudit.at.desc())))


def temp_password() -> str:
    return secrets.token_urlsafe(15)                       # 20 chars, within the 12-72 byte rule


# ------------------------------------------------------------------ one-time MFA recovery codes
def _code_hash(code: str) -> str:
    key = (ksettings.PRIVATE_SECRET_KEY or "").encode()
    return hmac.new(key, code.strip().lower().encode(), hashlib.sha256).hexdigest()


def new_recovery_codes(user_id: int, n: int = 10) -> list[str]:
    """Replace the user's recovery codes; only hashes are stored. Shown once, at enrolment."""
    codes = ["-".join(secrets.token_hex(3) for _ in range(3)) for _ in range(n)]
    with Session() as s:
        s.get(PrivateUser, user_id).recovery_hashes = [_code_hash(c) for c in codes]
        s.commit()
    return codes


def use_recovery_code(user_id: int, code: str) -> bool:
    """Sign in with a one-time recovery code instead of the authenticator (lost phone)."""
    if not code or len(code.strip()) < 10:
        return False
    h = _code_hash(code)
    with Session() as s:
        u = s.get(PrivateUser, user_id)
        if not u or not u.mfa_enabled:
            return False
        stored = list(u.recovery_hashes or [])
        for x in stored:
            if hmac.compare_digest(x, h):
                u.recovery_hashes = [y for y in stored if y != x]
                audit(s, u, "recovery_code_used", u.id, f"{len(stored) - 1} codes left")
                s.commit()
                return True
    return False


def create_user(username: str, password: str, role: str, relation: str | None = None,
                display_name: str | None = None, must_change: bool = False,
                actor: PrivateUser | None = None) -> PrivateUser:
    """must_change=True for passwords someone else knows (installer-generated, or the temporary one the
    admin gives a family member): after their authenticator is set up they must choose their own."""
    init_db()
    if role not in ("admin", "subadmin"):
        raise NotAllowed("role must be admin or subadmin")
    if role == "subadmin" and relation not in FAMILY_RELATIONS:
        raise NotAllowed("Sub-admins must be immediate family: " + ", ".join(FAMILY_RELATIONS.values()))
    with Session() as s:
        if role == "admin" and s.scalar(select(PrivateUser.id).where(PrivateUser.role == "admin")):
            raise NotAllowed("An admin already exists")
        if username.lower() == BREAKGLASS_USER or s.scalar(
                select(PrivateUser.id).where(PrivateUser.username == username.lower())):
            raise NotAllowed("Username taken")
        u = PrivateUser(username=username.lower(), password_hash=_hash(password), role=role,
                        relation="self" if role == "admin" else relation, display_name=display_name,
                        must_change_password=must_change)
        s.add(u)
        s.flush()
        audit(s, actor, f"create_{role}", u.id, f"{u.username} ({u.relation})")
        s.commit()
        return u


def change_password(user_id: int, current: str, new: str) -> None:
    """Own password change; signs out the user's other sessions."""
    with Session() as s:
        u = s.get(PrivateUser, user_id)
        if not u or not bcrypt.checkpw(current.encode()[:72], u.password_hash.encode()):
            raise NotAllowed("Your current password is incorrect")
        if new == current:
            raise NotAllowed("Choose a password different from the current one")
        u.password_hash = _hash(new)
        u.must_change_password = False
        u.session_epoch = (u.session_epoch or 0) + 1
        s.commit()


def verify_password(username: str, password: str) -> PrivateUser | None:
    init_db()
    with Session() as s:
        u = s.scalar(select(PrivateUser).where(PrivateUser.username == username.lower(), PrivateUser.active))
    pwb = password.encode()[:72]
    ok = bcrypt.checkpw(pwb, (u.password_hash if u else _DUMMY).encode())
    if not (u and ok) or not usable(u):
        return None
    return u


def usable(u: PrivateUser) -> bool:
    """Active, and for the break-glass account only inside its root-set window."""
    if not u.active:
        return False
    if u.role == "breakglass":
        exp = _aware(u.expires_at)
        return exp is not None and exp > _utcnow()
    return True


def start_totp(user_id: int) -> str:
    """Create (once) and return the TOTP secret for enrolment."""
    with Session() as s:
        u = s.get(PrivateUser, user_id)
        secret = decrypt(u.totp_secret_enc)
        if not secret:
            secret = pyotp.random_base32()
            u.totp_secret_enc = encrypt(secret)
            s.commit()
        return secret


def check_totp(user_id: int, code: str, enrol: bool = False) -> bool:
    """Valid, unused code (±30 s). With enrol=True this also switches MFA on."""
    import hmac
    code = "".join(c for c in code if c.isdigit())
    with Session() as s:
        u = s.get(PrivateUser, user_id)
        secret = decrypt(u.totp_secret_enc)
        if not secret or len(code) != 6 or (not enrol and not u.mfa_enabled):
            return False
        now_step = int(dt.datetime.now(dt.timezone.utc).timestamp()) // 30
        totp = pyotp.TOTP(secret)
        for step in (now_step - 1, now_step, now_step + 1):
            if hmac.compare_digest(totp.generate_otp(step), code):
                if u.mfa_last_step is not None and step <= u.mfa_last_step:
                    return False                          # replayed code
                u.mfa_last_step = step
                if enrol:
                    u.mfa_enabled = True
                s.commit()
                return True
    return False


def link_kite_account(owner_id: int, label: str, api_key: str, api_secret: str, family_confirmed: bool,
                      acting_admin_id: int) -> KiteAccount:
    """Admin links a person's Kite app. Sub-admin accounts need an explicit family declaration,
    because by sharing the static IP you are declaring to Zerodha that they are immediate family."""
    with Session() as s:
        admin = s.get(PrivateUser, acting_admin_id)
        owner = s.get(PrivateUser, owner_id)
        if not admin or admin.role != "admin":
            raise NotAllowed("Only the admin can link accounts")
        if owner.role == "subadmin" and not family_confirmed:
            raise NotAllowed("Confirm this person is immediate family before sharing the static IP")
        if s.scalar(select(KiteAccount.id).where(KiteAccount.owner_id == owner_id)):
            raise NotAllowed("This person already has a linked Zerodha account")
        a = KiteAccount(owner_id=owner_id, label=label, api_key=api_key.strip(), api_secret_enc=encrypt(api_secret.strip()),
                        family_declared_at=dt.datetime.now(dt.timezone.utc) if owner.role == "subadmin" else None)
        s.add(a)
        s.flush()
        audit(s, admin, "link_zerodha", owner_id, f"label={label!r} family_declared={owner.role == 'subadmin'}")
        s.commit()
        return a


def link_dhan_account(owner_id: int, label: str, client_id: str, api_key: str, api_secret: str,
                      family_confirmed: bool, acting_admin_id: int):
    """Admin links a person's Dhan account (API key mode). Same family rule as Zerodha: every account sends
    orders from this VM's static IP, and Dhan maps family accounts to one IP only after verification."""
    from .kite.store import DhanAccount
    with Session() as s:
        admin = s.get(PrivateUser, acting_admin_id)
        owner = s.get(PrivateUser, owner_id)
        if not admin or admin.role != "admin":
            raise NotAllowed("Only the admin can link accounts")
        if not owner or owner.role not in ("admin", "subadmin"):
            raise NotAllowed("No such person")
        if owner.role == "subadmin" and not family_confirmed:
            raise NotAllowed("Confirm this person is immediate family before sharing the static IP")
        if s.scalar(select(DhanAccount.id).where(DhanAccount.owner_id == owner_id)):
            raise NotAllowed("This person already has a linked Dhan account")
        if not client_id.strip().isdigit():
            raise NotAllowed("The Dhan client ID is a number (Dhan Web -> Profile)")
        a = DhanAccount(owner_id=owner_id, label=label, client_id=client_id.strip(), api_key=api_key.strip(),
                        api_secret_enc=encrypt(api_secret.strip()),
                        family_declared_at=dt.datetime.now(dt.timezone.utc) if owner.role == "subadmin" else None)
        s.add(a)
        s.flush()
        audit(s, admin, "link_dhan", owner_id, f"label={label!r} family_declared={owner.role == 'subadmin'}")
        s.commit()
        return a


def dhan_account_of(user_id: int):
    from .kite.store import DhanAccount
    with Session() as s:
        return s.scalar(select(DhanAccount).where(DhanAccount.owner_id == user_id))


def account_of(user_id: int) -> KiteAccount | None:
    with Session() as s:
        return s.scalar(select(KiteAccount).where(KiteAccount.owner_id == user_id))


def users() -> list[PrivateUser]:
    with Session() as s:
        return list(s.scalars(select(PrivateUser).order_by(PrivateUser.role, PrivateUser.username)))


# ------------------------------------------------------------------ recovery (admin, break-glass, root)
def _check_recovery(s, actor: PrivateUser | None, target: PrivateUser | None) -> PrivateUser:
    """root may recover anyone; break-glass may recover the admin and family; the admin may recover family."""
    if not target or target.role == "breakglass":
        raise NotAllowed("No such person")
    if actor is None:
        return target
    actor = s.get(PrivateUser, actor.id)
    if not actor or not usable(actor):
        raise NotAllowed("Not allowed")
    if actor.role == "breakglass" or (actor.role == "admin" and target.role == "subadmin"):
        return target
    raise NotAllowed("Not allowed")


def reset_mfa(target_id: int, actor: PrivateUser | None = None) -> None:
    """Lost phone: their authenticator is removed; they set up a new one at next sign-in. Signs them out."""
    with Session() as s:
        u = _check_recovery(s, actor, s.get(PrivateUser, target_id))
        u.mfa_enabled, u.totp_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
        u.session_epoch = (u.session_epoch or 0) + 1
        audit(s, actor, "reset_mfa", u.id, u.username)
        s.commit()


def set_temp_password(target_id: int, actor: PrivateUser | None = None) -> str:
    """Forgotten password: a temporary one they must replace after signing in. Signs them out."""
    pw = temp_password()
    with Session() as s:
        u = _check_recovery(s, actor, s.get(PrivateUser, target_id))
        u.password_hash, u.must_change_password = _hash(pw), True
        u.session_epoch = (u.session_epoch or 0) + 1
        audit(s, actor, "temp_password", u.id, u.username)
        s.commit()
    return pw


def set_active(target_id: int, active: bool, actor: PrivateUser | None = None) -> None:
    with Session() as s:
        u = _check_recovery(s, actor, s.get(PrivateUser, target_id))
        if u.role != "subadmin":
            raise NotAllowed("Only family sub-admins can be deactivated")
        u.active = active
        u.session_epoch = (u.session_epoch or 0) + 1
        if not active:
            from .kite.store import DhanAccount
            for M in (KiteAccount, DhanAccount):
                a = s.scalar(select(M).where(M.owner_id == u.id))
                if a:
                    a.trading_enabled = False
        audit(s, actor, "reactivate" if active else "deactivate", u.id, u.username)
        s.commit()


def emergency_stop(actor: PrivateUser | None = None, reason: str = "") -> int:
    """Switch trading off on every linked Zerodha and Dhan account at once. Protective exits (GTT stop/target on
    positions already bought) are left in place. Turning trading back on is a normal admin decision."""
    with Session() as s:
        if actor is not None:
            a = s.get(PrivateUser, actor.id)
            if not a or not usable(a) or a.role not in ("admin", "breakglass"):
                raise NotAllowed("Not allowed")
        n = 0
        from .kite.store import DhanAccount
        for M in (KiteAccount, DhanAccount):
            for acct in s.scalars(select(M).where(M.trading_enabled)):
                acct.trading_enabled, n = False, n + 1
        audit(s, actor, "emergency_stop", None, f"{n} accounts switched off. {reason}".strip())
        s.commit()
    return n


# ------------------------------------------------------------------ break-glass
def activate_breakglass(minutes: int = 60) -> str:
    """Root only (server CLI). Enables the 'breakglass' account for a limited window with a fresh random
    password (printed once, never stored) and a fresh authenticator enrolment at sign-in. It can recover
    accounts and stop trading, but cannot trade, link Zerodha apps or see research."""
    if not 5 <= minutes <= BREAKGLASS_MAX_MINUTES:
        raise NotAllowed(f"Window must be 5-{BREAKGLASS_MAX_MINUTES} minutes")
    init_db()
    pw = temp_password()
    exp = _utcnow() + dt.timedelta(minutes=minutes)
    with Session() as s:
        u = s.scalar(select(PrivateUser).where(PrivateUser.username == BREAKGLASS_USER))
        if u and u.role != "breakglass":
            raise NotAllowed(f"A person named '{BREAKGLASS_USER}' exists; rename them first")
        if not u:
            u = PrivateUser(username=BREAKGLASS_USER, role="breakglass", relation=None,
                            display_name="Break-glass (emergency)", password_hash=_hash(pw))
            s.add(u)
            s.flush()
        u.password_hash, u.active, u.expires_at, u.must_change_password = _hash(pw), True, exp, False
        u.mfa_enabled, u.totp_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
        u.session_epoch = (u.session_epoch or 0) + 1
        audit(s, None, "breakglass_on", u.id, f"until {exp:%Y-%m-%d %H:%M} UTC ({minutes} min)")
        s.commit()
    return pw


def deactivate_breakglass() -> bool:
    init_db()
    with Session() as s:
        u = s.scalar(select(PrivateUser).where(PrivateUser.username == BREAKGLASS_USER))
        if not u or not u.active:
            return False
        u.active, u.expires_at = False, None
        u.mfa_enabled, u.totp_secret_enc, u.recovery_hashes = False, None, []
        u.session_epoch = (u.session_epoch or 0) + 1
        audit(s, None, "breakglass_off", u.id)
        s.commit()
        return True


def set_admin(username: str, password: str) -> bool:
    """Root on the server sets the private-app admin's own username and password (kamao-admin setup).
    Creates the admin if there is none, else updates the one admin (renaming it if asked). The password
    is the owner's own choice, so no forced change; the authenticator is kept (or set up at first sign-in);
    every other session is signed out. Returns True if the admin was created."""
    init_db()
    username = username.strip().lower()
    if not username or username == BREAKGLASS_USER:
        raise NotAllowed("Choose a different username")
    with Session() as s:
        admin = s.scalar(select(PrivateUser).where(PrivateUser.role == "admin"))
        if admin is None:
            pass
        else:
            other = s.scalar(select(PrivateUser).where(PrivateUser.username == username, PrivateUser.id != admin.id))
            if other:
                raise NotAllowed(f"Username {username} belongs to someone else")
            admin.username, admin.password_hash = username, _hash(password)
            admin.must_change_password, admin.active = False, True
            admin.session_epoch = (admin.session_epoch or 0) + 1
            audit(s, None, "admin_password_set", admin.id, username)
            s.commit()
            return False
    create_user(username, password, "admin", display_name=username, must_change=False)
    return True


def find_user(username: str) -> PrivateUser | None:
    init_db()
    with Session() as s:
        return s.scalar(select(PrivateUser).where(PrivateUser.username == username.lower()))
