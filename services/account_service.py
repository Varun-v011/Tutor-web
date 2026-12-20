"""
services/account_service.py
Shared helpers for every role: passwords, access tokens, reset/invite links.
"""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from email_validator import EmailNotValidError, validate_email
from flask_jwt_extended import create_access_token

from config.settings import settings
from extensions import db
from models.tables import PasswordResetToken

logger = logging.getLogger(__name__)

HOME_BY_ROLE      = {"student": "/dashboard", "tutor": "/tutor", "admin": "/admin"}
INVITE_TTL_DAYS   = 7
MAX_PASSWORD_BYTES = 72          # bcrypt limit

# Used when the email is unknown, so "no such user" takes as long as "wrong password"
_DUMMY_HASH = bcrypt.hashpw(b"not-a-real-password", bcrypt.gensalt()).decode()


# ── Input rules ───────────────────────────────────────────────────────────────

def normalize_email(value) -> str:
    try:
        return validate_email((value or "").strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        raise ValueError("Please enter a valid email address.")


def check_password_rules(password: str) -> None:
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if len(password.encode()) > MAX_PASSWORD_BYTES:
        raise ValueError("Password is too long (maximum 72 bytes).")


# ── Passwords ─────────────────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, stored_hash) -> bool:
    candidate = stored_hash or _DUMMY_HASH
    try:
        ok = bcrypt.checkpw(password.encode()[:MAX_PASSWORD_BYTES], candidate.encode())
    except ValueError:
        return False
    return ok and bool(stored_hash)


# ── Access tokens ─────────────────────────────────────────────────────────────

def issue_access_token(user) -> str:
    return create_access_token(identity=user.id, additional_claims={"role": user.role})


# ── Reset / invite links (only a hash of the token is stored) ────────────────

def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_link_token(user, purpose: str) -> str:
    """Create a one-time token ('reset' or 'invite'). Caller commits."""
    PasswordResetToken.query.filter_by(user_id=user.id, purpose=purpose, used=False).delete()
    raw = secrets.token_urlsafe(48)
    ttl = (timedelta(days=INVITE_TTL_DAYS) if purpose == "invite"
           else timedelta(minutes=settings.PASSWORD_RESET_TOKEN_TTL_MINUTES))
    db.session.add(PasswordResetToken(
        user_id=user.id, purpose=purpose, token=hash_token(raw),
        expires_at=datetime.now(timezone.utc) + ttl,
    ))
    return raw


def find_token(raw: str, purposes=("reset", "invite")):
    row = PasswordResetToken.query.filter(
        PasswordResetToken.token == hash_token(raw),
        PasswordResetToken.used.is_(False),
        PasswordResetToken.user_id.isnot(None),
        PasswordResetToken.purpose.in_(purposes),
    ).first()
    if not row or row.expires_at < datetime.now(timezone.utc):
        return None
    return row


def send_link_email(user, raw_token: str, purpose: str):
    """Email the link. Returns (url, delivered_now). Never raises."""
    from services.email_service import _text_to_html, send_email

    name = user.name or "there"
    if purpose == "invite":
        url     = f"{settings.FRONTEND_URL}/set-password?token={raw_token}"
        subject = "You’re invited to teach on Lingua"
        label   = "Set your password"
        text = (f"Hi {name},\n\nYou’ve been invited to join Lingua as a tutor. "
                f"Set your password to activate your account (the link works for {INVITE_TTL_DAYS} days):\n\n"
                f"{url}\n\nIf you weren’t expecting this, you can ignore this email.")
    else:
        url     = f"{settings.FRONTEND_URL}/reset-password?token={raw_token}"
        subject = "Reset your Lingua password"
        label   = "Reset Password"
        text = (f"Hi {name},\n\nUse the link below to reset your password "
                f"(it expires in {settings.PASSWORD_RESET_TOKEN_TTL_MINUTES} minutes):\n\n"
                f"{url}\n\nIf you didn’t request this, you can ignore this email.")
    try:
        sent = send_email(to=user.email, subject=subject, text_body=text,
                          html_body=_text_to_html(text, url, label), to_name=user.name)
    except Exception:
        logger.exception("Could not send %s email to %s", purpose, user.email)
        sent = False
    return url, sent