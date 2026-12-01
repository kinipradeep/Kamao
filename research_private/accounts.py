"""Private app users: one admin + close-family sub-admins, each with their own Zerodha account.

Why family only: every account places API orders from the VM's single static IP, and Zerodha/NSE
allow sharing a static IP only with immediate family (spouse, dependent children, dependent
parents). Each person needs their own Kite Connect app (API key) under the admin's developer
profile, and logs in to Zerodha themselves every day.
"""
from __future__ import annotations
import datetime as dt
import bcrypt
import pyotp
from sqlalchemy import select
from .kite.crypto import decrypt, encrypt
from .kite.store import KiteAccount, PrivateUser, Session, init_db

FAMILY_RELATIONS = {"spouse": "Spouse", "dependent_child": "Dependent child", "dependent_parent": "Dependent parent"}
_DUMMY = bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()


class NotAllowed(Exception):
    pass


def _hash(pw: str) -> str:
    if not 12 <= len(pw.encode()) <= 72:
        raise NotAllowed("Password must be 12-72 bytes")
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=12)).decode()


def create_user(username: str, password: str, role: str, relation: str | None = None,
                display_name: str | None = None, must_change: bool = False) -> PrivateUser:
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
        if s.scalar(select(PrivateUser.id).where(PrivateUser.username == username.lower())):
            raise NotAllowed("Username taken")
        u = PrivateUser(username=username.lower(), password_hash=_hash(password), role=role,
                        relation="self" if role == "admin" else relation, display_name=display_name,
                        must_change_password=must_change)
        s.add(u)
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
    return u if (u and ok) else None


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
        s.commit()
        return a


def account_of(user_id: int) -> KiteAccount | None:
    with Session() as s:
        return s.scalar(select(KiteAccount).where(KiteAccount.owner_id == user_id))


def users() -> list[PrivateUser]:
    with Session() as s:
        return list(s.scalars(select(PrivateUser).order_by(PrivateUser.role, PrivateUser.username)))
