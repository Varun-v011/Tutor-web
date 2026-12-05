"""
routes/student_auth.py — migrated from Supabase auth to local JWT (Flask-JWT-Extended).

Endpoints:
  POST /auth/student/register  — create account + return JWT
  POST /auth/student/login     — email/password login + return JWT
  POST /auth/student/sync      — kept for compatibility; now issues/refreshes JWT from body
  POST /auth/student/me        — verify JWT, return student profile
  POST /auth/student/logout    — client-side; just returns ok
  POST /auth/student/forgot-password  — sends reset token via email
  POST /auth/student/reset-password   — consumes reset token, sets new password
"""
import logging
import secrets
import uuid
from datetime import datetime, timezone, timedelta

import bcrypt
from flask import Blueprint, jsonify, request
from flask_jwt_extended import (
    create_access_token,
    decode_token,
    jwt_required,
    get_jwt_identity,
)

from config.settings import settings
from extensions import db
from models.tables import Student, PasswordResetToken

logger = logging.getLogger(__name__)
student_auth_bp = Blueprint("student_auth", __name__, url_prefix="/auth/student")

STUDENT_FIELDS = (
    "id", "name", "email", "phone", "language", "difficulty",
    "learning_goal", "needs_onboarding", "provider", "status",
    "auth_user_id", "cefr_level", "overall_score",
)


def _student_dict(s: Student) -> dict:
    return {f: getattr(s, f, None) for f in STUDENT_FIELDS}


def _issue_token(student_id: str) -> str:
    return create_access_token(identity=student_id)


# ── Register ──────────────────────────────────────────────────────────────────

@student_auth_bp.route("/register", methods=["POST"])
def register():
    data     = request.get_json(silent=True) or {}
    name     = (data.get("name") or "").strip()
    email    = (data.get("email") or "").strip().lower()
    password = (data.get("password") or "")

    if not name or not email or not password:
        return jsonify({"error": "Name, email, and password are required."}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters."}), 400
    if "@" not in email:
        return jsonify({"error": "Invalid email address."}), 400

    if Student.query.filter_by(email=email).first():
        return jsonify({"error": "An account with this email already exists."}), 409

    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

    student = Student(
        id               = str(uuid.uuid4()),
        name             = name,
        email            = email,
        password_hash    = hashed,
        phone            = data.get("phone") or None,
        language         = data.get("language") or "English",
        difficulty       = data.get("difficulty") or "intermediate",
        learning_goal    = data.get("learning_goal") or None,
        provider         = "email",
        needs_onboarding = True,
        status           = "signed_up",
    )
    try:
        db.session.add(student)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error("Register error: %s", exc)
        return jsonify({"error": "Could not create account."}), 500

    token = _issue_token(student.id)
    logger.info("Registered student: %s", email)
    return jsonify({"ok": True, "access_token": token, "student": _student_dict(student)}), 201


# ── Login ─────────────────────────────────────────────────────────────────────

@student_auth_bp.route("/login", methods=["POST"])
def login():
    data     = request.get_json(silent=True) or {}
    email    = (data.get("email") or "").strip().lower()
    password = (data.get("password") or "")

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    student = Student.query.filter_by(email=email).first()
    if not student or not student.password_hash:
        return jsonify({"error": "Invalid credentials."}), 401

    if not bcrypt.checkpw(password.encode(), student.password_hash.encode()):
        return jsonify({"error": "Invalid credentials."}), 401

    token = _issue_token(student.id)
    logger.info("Student login: %s", email)
    return jsonify({"ok": True, "access_token": token, "student": _student_dict(student)})


# ── Sync (compatibility shim) ─────────────────────────────────────────────────
# Old frontend called /sync with a Supabase access_token.
# New frontend calls /sync with our JWT.
# This route now accepts our JWT, updates optional quiz fields, returns student.

@student_auth_bp.route("/sync", methods=["POST"])
def sync_student():
    data         = request.get_json(silent=True) or {}
    access_token = (data.get("access_token") or "").strip()

    if not access_token:
        return jsonify({"error": "Missing access_token."}), 400

    try:
        decoded    = decode_token(access_token)
        student_id = decoded["sub"]
    except Exception:
        return jsonify({"error": "Invalid or expired token."}), 401

    student = db.session.get(Student, student_id)
    if not student:
        return jsonify({"error": "Student not found."}), 404

    # Update optional quiz fields if provided
    for field in ("language", "difficulty", "learning_goal"):
        val = data.get(field)
        if val:
            setattr(student, field, val)

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error("Sync error: %s", exc)
        return jsonify({"error": "Could not sync profile."}), 500

    return jsonify({"ok": True, "student": _student_dict(student)})


# ── Me ────────────────────────────────────────────────────────────────────────

@student_auth_bp.route("/me", methods=["POST"])
def me():
    data         = request.get_json(silent=True) or {}
    access_token = (data.get("access_token") or "").strip()

    if not access_token:
        return jsonify({"error": "Missing access_token."}), 400

    try:
        decoded    = decode_token(access_token)
        student_id = decoded["sub"]
    except Exception:
        return jsonify({"error": "Invalid or expired token."}), 401

    student = db.session.get(Student, student_id)
    if not student:
        return jsonify({"error": "Student profile not found."}), 404

    return jsonify({"ok": True, "student": _student_dict(student)})


# ── Logout ────────────────────────────────────────────────────────────────────

@student_auth_bp.route("/logout", methods=["POST"])
def logout():
    # JWT is stateless — client discards the token.
    # For token blacklisting add flask-jwt-extended blocklist later.
    return jsonify({"ok": True})


# ── Forgot password ───────────────────────────────────────────────────────────

@student_auth_bp.route("/forgot-password", methods=["POST"])
def forgot_password():
    data  = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()

    if not email:
        return jsonify({"error": "Email is required."}), 400

    student = Student.query.filter_by(email=email).first()
    # Always return 200 to avoid email enumeration
    if not student:
        return jsonify({"ok": True, "message": "If that email exists, a reset link has been sent."})

    # Invalidate old tokens
    PasswordResetToken.query.filter_by(student_id=student.id, used=False).delete()

    token_val = secrets.token_urlsafe(48)
    expires   = datetime.now(timezone.utc) + timedelta(
        minutes=settings.PASSWORD_RESET_TOKEN_TTL_MINUTES
    )
    db.session.add(PasswordResetToken(
        student_id=student.id,
        token=token_val,
        expires_at=expires,
    ))
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error("Forgot-password DB error: %s", exc)
        return jsonify({"error": "Server error."}), 500

    reset_url = f"{settings.FRONTEND_URL}/reset-password?token={token_val}"
    try:
        from services.email_service import send_email
        send_email(
            to=email,
            subject="Reset your Lingua password",
            text_body=(
                f"Hi {student.name or 'there'},\n\n"
                f"Click the link below to reset your password (expires in "
                f"{settings.PASSWORD_RESET_TOKEN_TTL_MINUTES} minutes):\n\n"
                f"{reset_url}\n\n"
                f"If you didn't request this, ignore this email."
            ),
            context_data={"reset_url": reset_url, "student_name": student.name},
        )
    except Exception as exc:
        logger.error("Reset email failed: %s", exc)

    return jsonify({"ok": True, "message": "If that email exists, a reset link has been sent."})


# ── Reset password ────────────────────────────────────────────────────────────

@student_auth_bp.route("/reset-password", methods=["POST"])
def reset_password():
    data      = request.get_json(silent=True) or {}
    token_val = (data.get("token") or "").strip()
    password  = (data.get("password") or "")

    if not token_val or not password:
        return jsonify({"error": "Token and new password are required."}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters."}), 400

    record = PasswordResetToken.query.filter_by(token=token_val, used=False).first()
    if not record:
        return jsonify({"error": "Invalid or expired reset token."}), 400
    if record.expires_at < datetime.now(timezone.utc):
        return jsonify({"error": "Reset token has expired. Request a new one."}), 400

    student = db.session.get(Student, record.student_id)
    if not student:
        return jsonify({"error": "Account not found."}), 404

    try:
        student.password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
        record.used = True
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error("Reset password DB error: %s", exc)
        return jsonify({"error": "Could not update password."}), 500

    new_token = _issue_token(student.id)
    logger.info("Password reset for student: %s", student.email)
    return jsonify({"ok": True, "access_token": new_token})
