from flask import Blueprint, request, jsonify, make_response
import bcrypt, os, re, logging
from extensions import db
from models.tables import AdminUser

IS_PROD = os.getenv("FLASK_ENV") == "production"

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r'^[a-zA-Z0-9._-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')


@auth_bp.route("/login", methods=["POST"])
def login():
    try:
        data     = request.get_json(silent=True) or {}
        email    = data.get("email", "").strip().lower()
        password = data.get("password", "")

        if not email or not password:
            return jsonify({"error": "Email and password required"}), 400

        if not EMAIL_PATTERN.match(email):
            return jsonify({"error": "Invalid email format"}), 400

        if len(password) < 8:
            return jsonify({"error": "Password must be at least 8 characters"}), 400

        # Fetch from local PostgreSQL
        admin = AdminUser.query.filter_by(email=email).first()

        if not admin:
            logger.warning("Login attempt: user not found — %s", email)
            return jsonify({"error": "Invalid credentials"}), 401

        if not bcrypt.checkpw(password.encode(), admin.password_hash.encode()):
            logger.warning("Login attempt: wrong password — %s", email)
            return jsonify({"error": "Invalid credentials"}), 401

        admin_token = os.getenv("ADMIN_TOKEN")
        if not admin_token:
            logger.error("ADMIN_TOKEN not set in environment")
            return jsonify({"error": "Server configuration error"}), 500

        resp = make_response(jsonify({
            "ok":      True,
            "email":   email,
            "user_id": admin.id,
        }))
        resp.set_cookie(
            "admin_key",
            admin_token,
            httponly=True,
            samesite="Lax",
            secure=IS_PROD,
            path="/",
            max_age=60 * 60 * 24 * 7,
        )
        logger.info("Login successful — %s", email)
        return resp

    except Exception as e:
        logger.error("Login error: %s", e)
        return jsonify({"error": "Internal server error"}), 500


@auth_bp.route("/logout", methods=["POST"])
def logout():
    try:
        resp = make_response(jsonify({"ok": True}))
        resp.delete_cookie("admin_key", samesite="Lax", secure=IS_PROD, path="/")
        logger.info("Logout successful")
        return resp
    except Exception as e:
        logger.error("Logout error: %s", e)
        return jsonify({"error": "Internal server error"}), 500