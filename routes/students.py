"""
routes/student.py — everything a logged-in student's dashboard needs.

  GET   /student/dashboard              one call: profile, latest result, next session, history
  GET   /student/bookings?scope=        upcoming | past | all
  POST  /student/bookings/<id>/cancel   cancel (not within 2 hours of the start)
  GET   /student/results[?language=]    quiz history
  GET   /student/results/<id>           one attempt with per-question feedback
  PATCH /student/profile                name, phone, language, difficulty, learning_goal
"""
import logging
from datetime import timedelta

from flask import Blueprint, jsonify, request

from extensions import db
from middleware.auth_guard import current_user, student_required
from models.tables import DemoBooking, QuizAttempt
from services import booking_service as bs

logger     = logging.getLogger(__name__)
student_bp = Blueprint("student", __name__, url_prefix="/student")

DIFFICULTIES = {"beginner", "intermediate", "advanced"}


def _me():
    """The caller's student profile (created if missing)."""
    student = bs.student_for(current_user())
    db.session.commit()
    return student


def _split_bookings(student_id: str):
    now  = bs.now_utc()
    rows = (DemoBooking.query.filter_by(student_id=student_id)
            .order_by(DemoBooking.booking_start).all())
    upcoming = [b for b in rows if bs.is_active_booking(b, now)]
    past     = [b for b in rows if b not in upcoming]
    past.reverse()                      # most recent first
    return upcoming, past


@student_bp.get("/dashboard")
@student_required
def dashboard():
    student = _me()
    upcoming, past = _split_bookings(student.id)

    latest = bs.latest_attempt(student.id)
    recent = (QuizAttempt.query.filter_by(student_id=student.id)
              .order_by(QuizAttempt.created_at.desc()).limit(5).all())

    return jsonify({
        "ok": True,
        "profile": student.to_dict(),
        "latest_result": bs.attempt_summary(latest) if latest else None,
        "next_session": bs.booking_dict(upcoming[0]) if upcoming else None,
        "upcoming": [bs.booking_dict(b) for b in upcoming],
        "recent_attempts": [bs.attempt_summary(a) for a in recent],
        "stats": {
            "sessions_completed": sum(1 for b in past if b.status == "completed"),
            "quizzes_taken": QuizAttempt.query.filter_by(student_id=student.id).count(),
        },
    })


@student_bp.get("/bookings")
@student_required
def bookings():
    student = _me()
    upcoming, past = _split_bookings(student.id)
    scope = request.args.get("scope", "all")
    items = upcoming if scope == "upcoming" else past if scope == "past" else upcoming + past
    return jsonify([bs.booking_dict(b) for b in items])


@student_bp.post("/bookings/<booking_id>/cancel")
@student_required
def cancel(booking_id):
    student = _me()
    b = db.session.get(DemoBooking, booking_id)
    if not b or b.student_id != student.id:
        return jsonify({"error": "Booking not found."}), 404
    if b.status != "scheduled":
        return jsonify({"error": f"This session is already {b.status}."}), 409
    if b.booking_start - bs.now_utc() < timedelta(hours=bs.CANCEL_BEFORE_HOURS):
        return jsonify({"error": f"Sessions can only be cancelled at least {bs.CANCEL_BEFORE_HOURS} hours before they start."}), 409

    try:
        bs.cancel_booking(b)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Cancel booking failed")
        return jsonify({"error": "Could not cancel the session."}), 500

    return jsonify({"ok": True, "booking": bs.booking_dict(b)})


@student_bp.get("/results")
@student_required
def results():
    student = _me()
    q = QuizAttempt.query.filter_by(student_id=student.id)
    language = (request.args.get("language") or "").strip()
    if language:
        q = q.filter(QuizAttempt.language == language)
    attempts = q.order_by(QuizAttempt.created_at.desc()).limit(100).all()
    return jsonify([bs.attempt_summary(a) for a in attempts])


@student_bp.get("/results/<attempt_id>")
@student_required
def result_detail(attempt_id):
    student = _me()
    a = db.session.get(QuizAttempt, attempt_id)
    if not a or a.student_id != student.id:
        return jsonify({"error": "Result not found."}), 404
    return jsonify(bs.attempt_summary(a, detail=True))


@student_bp.patch("/profile")
@student_required
def update_profile():
    user    = current_user()
    student = _me()
    data    = request.get_json(silent=True) or {}

    try:
        if "name" in data:
            name = str(data["name"] or "").strip()
            if not name:
                raise ValueError("Name cannot be empty.")
            user.name = student.name = name[:120]
        if "phone" in data:
            phone = (str(data["phone"]).strip()[:30] or None) if data["phone"] else None
            user.phone = student.phone = phone
        if "language" in data and data["language"]:
            student.language = str(data["language"]).strip()[:60]
        if "difficulty" in data and data["difficulty"]:
            if str(data["difficulty"]).lower() not in DIFFICULTIES:
                raise ValueError("difficulty must be beginner, intermediate or advanced.")
            student.difficulty = str(data["difficulty"]).lower()
        if "learning_goal" in data:
            student.learning_goal = (str(data["learning_goal"]).strip()[:500] or None) if data["learning_goal"] else None
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Update profile failed")
        return jsonify({"error": "Could not update your profile."}), 500

    return jsonify({"ok": True, "profile": student.to_dict()})