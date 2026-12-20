"""
routes/auth.py — ONE login and ONE register for every role.
Replaces the old admin-only auth.py (same blueprint name and /auth prefix).

  POST /auth/register          student sign-up (role is always "student")
  POST /auth/login             any role -> access_token + user + redirect
  GET  /auth/me                current user (Authorization: Bearer <token>)
  POST /auth/logout            stateless; clears the legacy admin cookie
  POST /auth/forgot-password   emails a reset link (always answers 200)
  POST /auth/reset-password    consumes a reset OR tutor-invite token

The frontend sends:  Authorization: Bearer <access_token>
"""
import logging
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from config.settings import settings
from extensions import db, limiter
from middleware import auth_guard
from middleware.auth_guard import any_user, current_user
from models.tables import Student, User
from services import account_service as acct

logger  = logging.getLogger(__name__)
auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

IS_PROD      = settings.FLASK_ENV == "production"
DIFFICULTIES = {"beginner", "intermediate", "advanced"}


# ── helpers ───────────────────────────────────────────────────────────────────

def _user_view(user: User) -> dict:
    data = user.public_dict()
    if user.role == "student" and user.student_profile:
        data["student"] = user.student_profile.to_dict()
    if user.role == "tutor" and user.tutor_profile:
        data["tutor"] = {**user.tutor_profile.public_dict(), "status": user.tutor_profile.status}
    return data


def _session_payload(user: User) -> dict:
    return {
        "ok":           True,
        "access_token": acct.issue_access_token(user),
        "user":         _user_view(user),
        "redirect":     acct.HOME_BY_ROLE.get(user.role, "/"),
        # kept so the existing admin screens keep reading these
        "email":        user.email,
        "user_id":      user.id,
    }


def _error(message: str, status: int):
    return jsonify({"error": message}), status


# ── register (students only) ──────────────────────────────────────────────────

@auth_bp.post("/register")
@limiter.limit("10 per hour")
def register():
    data     = request.get_json(silent=True) or {}
    name     = (data.get("name") or "").strip()
    password = data.get("password") or ""

    try:
        email = acct.normalize_email(data.get("email"))
        acct.check_password_rules(password)
    except ValueError as exc:
        return _error(str(exc), 400)
    if not name:
        return _error("Please enter your name.", 400)

    if User.query.filter_by(email=email).first():
        return _error("An account with this email already exists.", 409)

    extras = {}
    if data.get("language"):
        extras["language"] = str(data["language"]).strip()[:60]
    if str(data.get("difficulty", "")).lower() in DIFFICULTIES:
        extras["difficulty"] = str(data["difficulty"]).lower()
    if data.get("learning_goal"):
        extras["learning_goal"] = str(data["learning_goal"]).strip()[:500]

    try:
        # The role is NEVER taken from the request: public sign-up is always a student.
        user = User(
            email=email, name=name[:120], role="student",
            phone=(str(data["phone"]).strip()[:30] if data.get("phone") else None),
            password_hash=acct.hash_password(password),
        )
        db.session.add(user)
        db.session.flush()

        # Claim the quiz-only profile created when this email took the placement test
        student = (
            Student.query
            .filter(func.lower(Student.email) == email, Student.user_id.is_(None))
            .order_by(Student.created_at.desc())
            .first()
        )
        if student:
            student.user_id = user.id
            student.name    = student.name or name
            student.phone   = student.phone or user.phone
            if extras.get("learning_goal") and not student.learning_goal:
                student.learning_goal = extras["learning_goal"]
        else:
            db.session.add(Student(
                user_id=user.id, name=name[:120], email=email, phone=user.phone,
                provider="email", status="signed_up", needs_onboarding=True, **extras,
            ))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _error("An account with this email already exists.", 409)
    except Exception:
        db.session.rollback()
        logger.exception("Register failed")
        return _error("Could not create your account.", 500)

    logger.info("Registered student %s", email)
    return jsonify(_session_payload(user)), 201


# ── login (any role) ──────────────────────────────────────────────────────────

@auth_bp.post("/login")
@limiter.limit("10 per minute")
def login():
    data     = request.get_json(silent=True) or {}
    password = data.get("password") or ""

    if not data.get("email") or not password:
        return _error("Email and password are required.", 400)

    try:
        email = acct.normalize_email(data["email"])
    except ValueError:
        return _error("Invalid credentials.", 401)

    user = User.query.filter_by(email=email).first()
    # Always run the hash check so timing doesn't reveal whether the email exists
    valid = acct.verify_password(password, user.password_hash if user else None)
    if not user or not valid:
        logger.warning("Failed login for %s", email)
        return _error("Invalid credentials.", 401)
    if not user.is_active:
        return _error("This account is disabled. Please contact support.", 403)

    user.last_login_at = datetime.now(timezone.utc)
    db.session.commit()

    resp = jsonify(_session_payload(user))

    # TRANSITIONAL: the current admin panel authenticates with this cookie.
    # Remove together with ALLOW_LEGACY_ADMIN_TOKEN once it sends the Bearer token.
    if user.role == "admin" and auth_guard.LEGACY_ENABLED and auth_guard.ADMIN_TOKEN:
        resp.set_cookie("admin_key", auth_guard.ADMIN_TOKEN, httponly=True, samesite="Lax",
                        secure=IS_PROD, path="/", max_age=60 * 60 * 24 * 7)

    logger.info("Login: %s (%s)", email, user.role)
    return resp


# ── current user / logout ─────────────────────────────────────────────────────

@auth_bp.get("/me")
@any_user
def me():
    user = current_user()
    return jsonify({
        "ok": True,
        "user": _user_view(user),
        "redirect": acct.HOME_BY_ROLE.get(user.role, "/"),
    })


@auth_bp.post("/logout")
def logout():
    resp = jsonify({"ok": True})
    resp.delete_cookie("admin_key", samesite="Lax", secure=IS_PROD, path="/")
    return resp


# ── forgot / reset password (students, tutors, admins) ───────────────────────

@auth_bp.post("/forgot-password")
@limiter.limit("5 per hour")
def forgot_password():
    data = request.get_json(silent=True) or {}
    generic = {"ok": True, "message": "If that email exists, a reset link has been sent."}

    try:
        email = acct.normalize_email(data.get("email"))
    except ValueError:
        return jsonify(generic)          # same answer: don't reveal anything

    user = User.query.filter_by(email=email).first()
    if not user or not user.is_active:
        return jsonify(generic)

    try:
        raw = acct.create_link_token(user, "reset")
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Forgot-password DB error")
        return jsonify(generic)

    acct.send_link_email(user, raw, "reset")
    return jsonify(generic)


@auth_bp.post("/reset-password")
@limiter.limit("10 per hour")
def reset_password():
    """Also used by invited tutors to set their first password."""
    data     = request.get_json(silent=True) or {}
    raw      = (data.get("token") or "").strip()
    password = data.get("password") or ""

    if not raw or not password:
        return _error("Token and new password are required.", 400)
    try:
        acct.check_password_rules(password)
    except ValueError as exc:
        return _error(str(exc), 400)

    record = acct.find_token(raw)
    if not record:
        return _error("This link is invalid or has expired. Please request a new one.", 400)

    user = db.session.get(User, record.user_id)
    if not user or not user.is_active:
        return _error("Account not available.", 404)

    try:
        user.password_hash = acct.hash_password(password)
        record.used = True
        if (record.purpose == "invite" and user.role == "tutor"
                and user.tutor_profile and data.get("accept_conduct")):
            user.tutor_profile.conduct_accepted_at = datetime.now(timezone.utc)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Reset password DB error")
        return _error("Could not update your password.", 500)

    logger.info("Password set for %s (%s)", user.email, record.purpose)
    return jsonify(_session_payload(user))