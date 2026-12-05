"""
routes/slots.py — demo slot booking on local PostgreSQL (SQLAlchemy).

Meeting links:
  MEETING_PROVIDER=jitsi  -> each booking gets a signed link to our own /meeting page
  MEETING_PROVIDER=google -> legacy Google Calendar + Meet link
"""
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request

from config.settings import settings
from extensions import db
from middleware.auth_guard import require_admin
from models.tables import DemoBooking, DemoSlot, Student
from services import meeting_service

logger = logging.getLogger(__name__)
slots_bp = Blueprint("slots", __name__, url_prefix="/slots")


def _parse_dt(value: str) -> datetime:
    """Parse ISO 8601. Naive values are read in CALENDAR_TIMEZONE (needs `pip install tzdata` on Windows)."""
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(settings.CALENDAR_TIMEZONE))
    return dt


# ══════════════════════════════════════════════════════════════
#  STUDENT-FACING ROUTES
# ══════════════════════════════════════════════════════════════

@slots_bp.route("", methods=["GET"])
def get_available_slots():
    try:
        now = datetime.now(timezone.utc)
        rows = (
            DemoSlot.query
            .filter(DemoSlot.is_active.is_(True), DemoSlot.slot_start > now)
            .order_by(DemoSlot.slot_start)
            .all()
        )
        return jsonify([s.to_dict() for s in rows if s.booked_seats < s.max_seats])
    except Exception:
        logger.exception("Failed to fetch available slots")
        return jsonify({"error": "Could not load slots."}), 500


@slots_bp.route("/<slot_id>/book", methods=["POST"])
def book_slot(slot_id):
    body          = request.get_json(silent=True) or {}
    student_id    = body.get("student_id")
    student_name  = body.get("student_name")
    student_email = body.get("student_email")
    language      = body.get("language", "English")
    cefr_level    = body.get("cefr_level", "")
    overall_score = body.get("overall_score", "")

    if not all([student_id, student_name, student_email]):
        return jsonify({"error": "student_id, student_name and student_email are required"}), 400

    try:
        # Row lock: two students booking the last seat at once can't both succeed.
        slot = db.session.get(DemoSlot, slot_id, with_for_update=True)
        if not slot or not slot.is_active:
            return jsonify({"error": "Slot not found or inactive"}), 404
        if slot.booked_seats >= slot.max_seats:
            return jsonify({"error": "Slot is fully booked"}), 409
        if slot.slot_start < datetime.now(timezone.utc):
            return jsonify({"error": "Slot has already passed"}), 410

        if DemoBooking.query.filter_by(student_id=student_id, status="scheduled").first():
            return jsonify({"error": "Student already has an active booking"}), 409

        booking = DemoBooking(
            student_id    = student_id,
            slot_id       = slot_id,
            booking_start = slot.slot_start,
            booking_end   = slot.slot_end,
            meet_link     = slot.meet_link,
            html_link     = slot.html_link,
            status        = "scheduled",
        )
        db.session.add(booking)
        db.session.flush()                      # assigns booking.id

        meet_link = slot.meet_link
        if settings.MEETING_PROVIDER == "jitsi":
            meet_link = meeting_service.join_link(booking)
            booking.meet_link = meet_link

        slot.booked_seats += 1

        student = db.session.get(Student, student_id)
        if student:
            student.status = "demo_booked"

        db.session.commit()

        # Email failure must never undo a successful booking
        try:
            _send_confirmation_email(
                student_name=student_name,
                student_email=student_email,
                language=language,
                cefr_level=cefr_level,
                overall_score=overall_score,
                slot_start=slot.slot_start,
                meet_link=meet_link,
            )
        except Exception:
            logger.exception("Confirmation email failed")

        logger.info("Student %s booked slot %s", student_id, slot_id)
        return jsonify({
            "ok":         True,
            "booking_id": booking.id,
            "meet_link":  meet_link,
            "html_link":  slot.html_link,
            "slot_start": slot.slot_start.isoformat(),
            "slot_end":   slot.slot_end.isoformat(),
        }), 201

    except Exception:
        db.session.rollback()
        logger.exception("Failed to book slot")
        return jsonify({"error": "Could not book this slot."}), 500


# ══════════════════════════════════════════════════════════════
#  ADMIN ROUTES
# ══════════════════════════════════════════════════════════════

@slots_bp.route("/admin", methods=["GET"])
@require_admin
def admin_get_all_slots():
    try:
        slots = DemoSlot.query.order_by(DemoSlot.slot_start).all()
        return jsonify([s.to_dict() for s in slots])
    except Exception:
        logger.exception("Admin: failed to fetch all slots")
        return jsonify({"error": "Could not load slots."}), 500


@slots_bp.route("/admin", methods=["POST"])
@require_admin
def admin_create_slot():
    body = request.get_json(silent=True) or {}
    if not body.get("slot_start") or not body.get("slot_end"):
        return jsonify({"error": "slot_start and slot_end are required"}), 400

    try:
        slot_start_dt = _parse_dt(body["slot_start"])
        slot_end_dt   = _parse_dt(body["slot_end"])
        max_seats     = max(1, int(body.get("max_seats", 1)))
        title         = body.get("title", "Demo Session Slot")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid date or max_seats."}), 400

    if slot_end_dt <= slot_start_dt:
        return jsonify({"error": "slot_end must be after slot_start."}), 400

    try:
        if settings.MEETING_PROVIDER == "google":
            from services.google_calendar_service import create_slot_event
            cal = create_slot_event(slot_start=slot_start_dt, slot_end=slot_end_dt, title=title)
        else:
            cal = {"meet_link": None, "html_link": None, "event_id": None}

        slot = DemoSlot(
            slot_start        = slot_start_dt,
            slot_end          = slot_end_dt,
            max_seats         = max_seats,
            booked_seats      = 0,
            is_active         = True,
            meet_link         = cal["meet_link"],
            html_link         = cal["html_link"],
            calendar_event_id = cal["event_id"],
        )
        db.session.add(slot)
        db.session.commit()

        logger.info("Admin created slot %s", slot.id)
        return jsonify({
            "ok":                True,
            "slot_id":           slot.id,
            "meet_link":         cal["meet_link"],
            "html_link":         cal["html_link"],
            "calendar_event_id": cal["event_id"],
        }), 201

    except Exception:
        db.session.rollback()
        logger.exception("Failed to create slot")
        return jsonify({"error": "Could not create slot."}), 500


@slots_bp.route("/admin/<slot_id>", methods=["PATCH"])
@require_admin
def admin_update_slot(slot_id):
    body = request.get_json(silent=True) or {}
    updates = {}
    try:
        if "is_active" in body:
            updates["is_active"] = bool(body["is_active"])
        if "max_seats" in body:
            updates["max_seats"] = max(1, int(body["max_seats"]))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid value."}), 400

    if not updates:
        return jsonify({"error": "Nothing to update."}), 400

    slot = db.session.get(DemoSlot, slot_id)
    if not slot:
        return jsonify({"error": "Slot not found."}), 404

    try:
        for k, v in updates.items():
            setattr(slot, k, v)
        db.session.commit()
        return jsonify({"ok": True, "updated": updates})
    except Exception:
        db.session.rollback()
        logger.exception("Failed to update slot")
        return jsonify({"error": "Could not update slot."}), 500


@slots_bp.route("/admin/<slot_id>", methods=["DELETE"])
@require_admin
def admin_delete_slot(slot_id):
    slot = db.session.get(DemoSlot, slot_id)
    if not slot:
        return jsonify({"error": "Slot not found"}), 404

    if slot.booked_seats and slot.booked_seats > 0:
        return jsonify({"error": "Cannot delete a slot with existing bookings."}), 409

    try:
        if slot.calendar_event_id:
            try:
                from services.google_calendar_service import delete_slot_event
                delete_slot_event(slot.calendar_event_id)
            except Exception as cal_err:
                logger.warning("Could not delete calendar event %s: %s", slot.calendar_event_id, cal_err)

        db.session.delete(slot)
        db.session.commit()
        return jsonify({"ok": True, "deleted_slot_id": slot_id})
    except Exception:
        db.session.rollback()
        logger.exception("Failed to delete slot")
        return jsonify({"error": "Could not delete slot."}), 500


# ══════════════════════════════════════════════════════════════
#  EMAIL HELPER
# ══════════════════════════════════════════════════════════════

def _send_confirmation_email(student_name, student_email, language,
                             cefr_level, overall_score, slot_start, meet_link):
    local = slot_start.astimezone(ZoneInfo(settings.CALENDAR_TIMEZONE))
    when  = f"{local.strftime('%A, %d %B %Y')} at {local.strftime('%I:%M %p')}"

    level_line = f"Level: {cefr_level} ({overall_score}/100)\n" if cefr_level else ""
    text_body = (
        f"Hi {student_name},\n\n"
        f"Your {language} demo session is booked!\n"
        f"{level_line}"
        f"When: {when}\n"
        f"Join here: {meet_link or 'Your teacher will share the link before the session.'}\n\n"
        f"The link opens 15 minutes before the start. Please be ready 5 minutes early!"
    )

    from services.email_service import send_email
    send_email(
        to=student_email,
        subject=f"Your {language} Demo Session is Confirmed! 🎓",
        text_body=text_body,
        context_data={"meet_link": meet_link, "student_name": student_name},
    )