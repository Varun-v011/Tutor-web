"""
routes/admin.py — migrated from Supabase to local PostgreSQL (SQLAlchemy).
Same endpoints and response shapes as before.
"""
import logging
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import func

from extensions import db
from middleware.auth_guard import require_admin
from models.tables import Student, DemoBooking

logger = logging.getLogger(__name__)
admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

ALLOWED_STATUSES = {
    "signed_up", "demo_booked", "demo_completed",
    "demo_no_show", "enrolled", "dropped"
}


@admin_bp.route("/dashboard")
@require_admin
def dashboard():
    return jsonify({"message": "Welcome, Admin", "email": "admin"})


@admin_bp.route("/students")
@require_admin
def get_students():
    try:
        students = Student.query.order_by(Student.created_at.desc()).all()
        return jsonify([s.to_dict() for s in students])
    except Exception as e:
        logger.error("Failed to fetch students: %s", e)
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/not-booked")
@require_admin
def not_booked():
    """Students who have signed up but not yet booked a demo."""
    try:
        students = (
            Student.query
            .filter(Student.status == "signed_up")
            .order_by(Student.created_at.desc())
            .all()
        )
        return jsonify([s.to_dict() for s in students])
    except Exception as e:
        logger.error("Failed to fetch not-booked: %s", e)
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/upcoming-demos")
@require_admin
def upcoming_demos():
    """Scheduled bookings that haven't happened yet."""
    try:
        now = datetime.now(timezone.utc)
        bookings = (
            DemoBooking.query
            .filter(
                DemoBooking.status == "scheduled",
                DemoBooking.booking_start > now,
            )
            .order_by(DemoBooking.booking_start)
            .all()
        )
        result = []
        for b in bookings:
            d = b.to_dict()
            # Attach student info for the admin table
            if b.student:
                d["student_name"]  = b.student.name
                d["student_email"] = b.student.email
                d["language"]      = b.student.language
                d["cefr_level"]    = b.student.cefr_level
            result.append(d)
        return jsonify(result)
    except Exception as e:
        logger.error("Failed to fetch upcoming demos: %s", e)
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/stats")
@require_admin
def stats():
    try:
        students = Student.query.with_entities(
            Student.id, Student.status, Student.overall_score, Student.language
        ).all()

        bookings = DemoBooking.query.with_entities(
            DemoBooking.id, DemoBooking.status, DemoBooking.booking_start
        ).all()

        now   = datetime.now(timezone.utc)
        total = len(students)

        booked     = sum(1 for s in students if s.status == "demo_booked")
        enrolled   = sum(1 for s in students if s.status == "enrolled")
        cold_leads = sum(1 for s in students if s.status == "signed_up")
        no_shows   = sum(1 for s in students if s.status == "demo_no_show")

        upcoming = sum(
            1 for b in bookings
            if b.status == "scheduled" and b.booking_start and b.booking_start > now
        )

        scores    = [s.overall_score for s in students if s.overall_score is not None]
        avg_score = round(sum(scores) / len(scores)) if scores else 0

        lang_counts: dict = {}
        for s in students:
            l = s.language or "Unknown"
            lang_counts[l] = lang_counts.get(l, 0) + 1

        return jsonify({
            "total_students":  total,
            "demo_booked":     booked,
            "enrolled":        enrolled,
            "cold_leads":      cold_leads,
            "upcoming_demos":  upcoming,
            "no_shows":        no_shows,
            "avg_score":       avg_score,
            "conversion_pct":  round(booked / total * 100) if total else 0,
            "lang_breakdown":  lang_counts,
        })
    except Exception as e:
        logger.error("Failed to fetch stats: %s", e)
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/students/<student_id>/status", methods=["POST"])
@require_admin
def update_status(student_id):
    body       = request.get_json(silent=True) or {}
    new_status = body.get("status")

    if new_status not in ALLOWED_STATUSES:
        return jsonify({"error": f"Invalid status. Allowed: {sorted(ALLOWED_STATUSES)}"}), 400

    student = db.session.get(Student, student_id)
    if not student:
        return jsonify({"error": "Student not found."}), 404

    try:
        student.status = new_status
        db.session.commit()
        logger.info("Admin updated student %s → %s", student_id, new_status)
        return jsonify({"ok": True, "status": new_status})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500
