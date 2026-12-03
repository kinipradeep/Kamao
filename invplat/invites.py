"""Invitation-only accounts. Shared by the admin console and the server command (kamao-admin)."""
from __future__ import annotations
import datetime as dt
import hashlib
import re
import secrets
from sqlalchemy import select
from . import security as sec
from . import settings
from .db import AdminAudit, Consent, Invite, Session, User

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InviteError(Exception):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _utc(d: dt.datetime | None) -> dt.datetime | None:
    return d.replace(tzinfo=dt.timezone.utc) if d is not None and d.tzinfo is None else d


def link(token: str) -> str:
    return f"{settings.SITE_URL}/invite/{token}"


def audit(s, actor: str, action: str, target: str | None = None, detail: str | None = None):
    s.add(AdminAudit(actor=actor[:255], action=action[:48], target=(target or "")[:255] or None,
                     detail=(detail or "")[:2000] or None))


def create(email: str, *, is_admin: bool = False, name: str = "", created_by: User | None = None,
           days: int | None = None) -> tuple[Invite, str]:
    """New one-time invitation. Returns (invite, raw token). The raw token is shown once and never stored."""
    email = (email or "").strip().lower()
    if not EMAIL.match(email) or len(email) > 254:
        raise InviteError("Enter a valid email address.")
    days = max(1, min(days or settings.INVITE_DAYS, 30))
    token = secrets.token_urlsafe(32)
    now = dt.datetime.now(dt.timezone.utc)
    with Session() as s:
        if s.scalar(select(User.id).where(User.email == email)):
            raise InviteError("That email already has an account. Use Reset password on the People page instead.")
        for old in s.scalars(select(Invite).where(Invite.email == email, Invite.used_at.is_(None),
                                                  Invite.revoked_at.is_(None))):
            old.revoked_at = now                     # one live invitation per email
        inv = Invite(token_hash=_hash(token), email=email, name=(name or "").strip()[:120] or None,
                     is_admin=is_admin, created_by=created_by.id if created_by else None,
                     created_at=now, expires_at=now + dt.timedelta(days=days))
        s.add(inv)
        audit(s, created_by.email if created_by else "server", "invite", email,
              f"{'admin' if is_admin else 'member'}, valid {days} days")
        s.commit()
        return inv, token


def find(token: str) -> Invite | None:
    """The invitation for this token if it is still usable (not used, revoked or expired)."""
    if not token or len(token) > 100:
        return None
    with Session() as s:
        inv = s.scalar(select(Invite).where(Invite.token_hash == _hash(token)))
    if not inv or inv.used_at or inv.revoked_at or _utc(inv.expires_at) < dt.datetime.now(dt.timezone.utc):
        return None
    return inv


def accept(token: str, name: str, password: str, alerts: bool) -> User:
    """Create the account from an invitation (single use) and log the DPDP consents."""
    inv = find(token)
    if not inv:
        raise InviteError("This invitation link has expired or was already used. Ask the admin for a new one.")
    if (err := sec.password_problem(password)):
        raise InviteError(err)
    now = dt.datetime.now(dt.timezone.utc)
    with Session() as s:
        inv = s.get(Invite, inv.id)
        if inv.used_at or inv.revoked_at:               # lost a race with another tab
            raise InviteError("This invitation link was already used.")
        if s.scalar(select(User.id).where(User.email == inv.email)):
            raise InviteError("That email already has an account. Log in instead.")
        u = User(email=inv.email, name=(name or inv.name or "").strip()[:120] or None,
                 password_hash=sec.hash_password(password), is_admin=inv.is_admin, invited_by=inv.created_by)
        s.add(u)
        s.flush()
        inv.used_at, inv.used_by = now, u.id
        s.add(Consent(user_id=u.id, purpose="account", notice_version=settings.NOTICE_VERSION, granted=True))
        s.add(Consent(user_id=u.id, purpose="email_alerts", notice_version=settings.NOTICE_VERSION, granted=alerts))
        audit(s, u.email, "invite_accepted", u.email, "admin" if u.is_admin else "member")
        s.commit()
        return u


def revoke(invite_id: int, actor: User | None) -> None:
    with Session() as s:
        inv = s.get(Invite, invite_id)
        if inv and not inv.used_at and not inv.revoked_at:
            inv.revoked_at = dt.datetime.now(dt.timezone.utc)
            audit(s, actor.email if actor else "server", "invite_revoked", inv.email)
            s.commit()


def pending() -> list[Invite]:
    now = dt.datetime.now(dt.timezone.utc)
    with Session() as s:
        rows = s.scalars(select(Invite).where(Invite.used_at.is_(None), Invite.revoked_at.is_(None))
                         .order_by(Invite.created_at.desc())).all()
    return [i for i in rows if _utc(i.expires_at) >= now]
