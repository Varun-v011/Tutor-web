"""
middleware/auth_guard.py — role-based access control.

    @admin_required            admin only
    @staff_required            tutor or admin
    @student_required          student only
    @tutor_required            tutor only
    @any_user                  any logged-in user

Roles are read from the DATABASE on every request (not from the token), so
disabling an account or changing a role takes effect immediately.

`require_admin` is kept as an alias so existing routes keep working.

TRANSITIONAL: while ALLOW_LEGACY_ADMIN_TOKEN=1 (default), the old static
ADMIN_TOKEN cookie/header still opens admin routes, so the current admin panel
keeps working until it moves to JWT. Set ALLOW_LEGACY_ADMIN_TOKEN=0 in .env
once the admin frontend sends the Authorization header, then remove ADMIN_TOKEN.
"""
import hmac
import os
from functools import wraps

from flask import g, jsonify, request
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request

from config.settings import settings  # noqa: F401  (makes sure .env is loaded)
from extensions import db
from models.tables import User

ADMIN_TOKEN    = os.getenv("ADMIN_TOKEN")
LEGACY_ENABLED = os.getenv("ALLOW_LEGACY_ADMIN_TOKEN", "1") == "1"


def legacy_admin_ok() -> bool:
    """True if the request carries the old static admin token (transitional)."""
    if not (LEGACY_ENABLED and ADMIN_TOKEN):
        return False
    key = request.headers.get("x-admin-key") or request.cookies.get("admin_key")
    return bool(key) and hmac.compare_digest(key, ADMIN_TOKEN)


def jwt_user():
    """The active User behind the Authorization header, or None."""
    try:
        verify_jwt_in_request()
        identity = get_jwt_identity()
    except Exception:
        return None
    user = db.session.get(User, identity) if identity else None
    return user if (user and user.is_active) else None


def current_user():
    """The User set by the decorator (None for the legacy admin token)."""
    return getattr(g, "current_user", None)


def roles_required(*roles):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = jwt_user()

            if user and user.role in roles:
                g.current_user = user
                return f(*args, **kwargs)

            if "admin" in roles and legacy_admin_ok():
                g.current_user = None
                return f(*args, **kwargs)

            if user:
                return jsonify({"error": "You do not have access to this."}), 403
            return jsonify({"error": "Please log in to continue."}), 401
        return wrapper
    return decorator


any_user         = roles_required("student", "tutor", "admin")
student_required = roles_required("student")
tutor_required   = roles_required("tutor")
staff_required   = roles_required("tutor", "admin")
admin_required   = roles_required("admin")

# Backwards compatible name used by the existing routes
require_admin = admin_required