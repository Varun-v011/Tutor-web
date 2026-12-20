"""
routes/meeting.py
GET /meeting/<booking_id>/join[?k=<key>]  ->  Jitsi join details + signed JWT

Who may join, and as what:
  admin                      any booking, as moderator, any time
  tutor                      ONLY their own bookings, as moderator, any time
  student (logged in)        their own booking, inside the time window
  anyone with the emailed ?k=  the booking's student, inside the time window
"""
import logging
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request

from config.settings import settings
from extensions import db
from middleware import auth_guard
from models.tables import DemoBooking
from services import meeting_service

logger = logging.getLogger(__name__)
meeting_bp = Blueprint("meeting", __name__, url_prefix="/meeting")

EARLY_MIN, LATE_MIN = 15, 30     # window: 15 min before start, 30 min after end


def _booking_tutor_id(booking):
    return booking.tutor_id or (booking.slot.tutor_id if booking.slot else None)


@meeting_bp.get("/<booking_id>/join")
def join(booking_id):
    booking = db.session.get(DemoBooking, booking_id)
    if not booking or booking.status != "scheduled" or not booking.booking_start:
        return jsonify({"error": "Meeting not found."}), 404

    user    = auth_guard.jwt_user()
    legacy  = user is None and auth_guard.legacy_admin_ok()
    key_ok  = meeting_service.check_key(booking.id, request.args.get("k", ""))
    role    = user.role if user else None

    privileged = False       # moderator, skips the time window
    if legacy or role == "admin":
        privileged = True
    elif role == "tutor":
        if _booking_tutor_id(booking) != user.id:
            return jsonify({"error": "This is not your session."}), 403
        privileged = True
    else:
        own = bool(role == "student" and user.student_profile
                   and user.student_profile.id == booking.student_id)
        if not (own or key_ok):
            return jsonify({"error": "This meeting link is not valid."}), 403

    start = booking.booking_start
    end   = booking.booking_end or start + timedelta(minutes=settings.EVENT_DURATION_MINUTES)
    now   = datetime.now(timezone.utc)
    opens = start - timedelta(minutes=EARLY_MIN)

    if not privileged:
        if now < opens:
            return jsonify({"error": "Too early.", "opens_at": opens.isoformat()}), 403
        if now > end + timedelta(minutes=LATE_MIN):
            return jsonify({"error": "This session has ended."}), 410

    if privileged:
        name  = (user.name if user else None) or settings.TUTOR_NAME
        email = (user.email if user else None) or settings.TUTOR_EMAIL
    else:
        name  = booking.student.name or "Student"
        email = booking.student.email

    room = meeting_service.room_name(booking)
    try:
        token = meeting_service.make_token(room, name, email, moderator=privileged)
    except Exception:
        logger.exception("Meeting token error")
        return jsonify({"error": "Meeting service is not configured."}), 500

    return jsonify({
        "domain":       settings.JITSI_DOMAIN,
        "room":         room,
        "jwt":          token,
        "display_name": name,
        "moderator":    privileged,
        "language":     booking.student.language,
        "starts_at":    start.isoformat(),
    })