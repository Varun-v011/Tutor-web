import hmac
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

EARLY_MIN, LATE_MIN = 15, 30


def _is_admin() -> bool:
    key = request.headers.get("x-admin-key") or request.cookies.get("admin_key")
    return bool(auth_guard.ADMIN_TOKEN and key and hmac.compare_digest(key, auth_guard.ADMIN_TOKEN))


@meeting_bp.get("/<booking_id>/join")
def join(booking_id):
    booking = db.session.get(DemoBooking, booking_id)
    if not booking or booking.status != "scheduled" or not booking.booking_start:
        return jsonify({"error": "Meeting not found."}), 404

    admin = _is_admin()
    if not admin and not meeting_service.check_key(booking.id, request.args.get("k", "")):
        return jsonify({"error": "This meeting link is not valid."}), 403

    start = booking.booking_start
    end   = booking.booking_end or start + timedelta(minutes=settings.EVENT_DURATION_MINUTES)
    now   = datetime.now(timezone.utc)
    opens = start - timedelta(minutes=EARLY_MIN)

    if not admin:
        if now < opens:
            return jsonify({"error": "Too early.", "opens_at": opens.isoformat()}), 403
        if now > end + timedelta(minutes=LATE_MIN):
            return jsonify({"error": "This session has ended."}), 410

    if admin:
        name, email = settings.TUTOR_NAME, settings.TUTOR_EMAIL
    else:
        name, email = booking.student.name or "Student", booking.student.email

    room = meeting_service.room_name(booking)
    try:
        token = meeting_service.make_token(room, name, email, moderator=admin)
    except Exception as exc:
        logger.error("Meeting token error: %s", exc)
        return jsonify({"error": "Meeting service is not configured."}), 500

    return jsonify({
        "domain": settings.JITSI_DOMAIN, "room": room, "jwt": token,
        "display_name": name, "moderator": admin,
        "language": booking.student.language, "starts_at": start.isoformat(),
    })