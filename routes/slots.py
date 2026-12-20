"""
routes/slots.py — demo slot booking.

Student-facing
  GET  /slots[?language=&difficulty=&tutor_id=]   open slots (public; no meeting links)
  POST /slots/<id>/book                           book as the logged-in student

Admin
  GET/POST /slots/admin, PATCH/DELETE /slots/admin/<id>
  (tutors manage their own slots through /tutor/slots)
"""
import logging
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request
from sqlalchemy import or_

from config.settings import settings
from extensions import db
from middleware.auth_guard import admin_required, current_user, student_required
from models.tables import DemoBooking, DemoSlot, User
from services import booking_service as bs
from services import meeting_service

logger = logging.getLogger(__name__)
slots_bp = Blueprint("slots", __name__, url_prefix="/slots")


# ── views ─────────────────────────────────────────────────────────────────────

def _tutor_card(slot):
    tutor = slot.tutor
    tp = tutor.tutor_profile if tutor else None
    if not tp:
        return None
    return {"id": tutor.id, "name": tutor.name, "headline": tp.headline,
            "verified": tp.verified_at is not None}


def _public_slot(slot) -> dict:
    """No meeting links here: those are only given to a student who booked."""
    return {
        "id": slot.id,
        "slot_start": slot.slot_start.isoformat(),
        "slot_end": slot.slot_end.isoformat(),
        "language": slot.language,
        "max_seats": slot.max_seats,
        "booked_seats": slot.booked_seats,
        "seats_left": max(0, (slot.max_seats or 1) - (slot.booked_seats or 0)),
        "tutor": _tutor_card(slot),
    }


def _slot_visible(slot, difficulty: str) -> bool:
    if not slot.tutor_id:                       # legacy slot without a tutor
        return True
    tutor = slot.tutor
    tp = tutor.tutor_profile if tutor else None
    if not (tutor and tutor.is_active and tp and tp.status == "active"):
        return False
    if difficulty and slot.language:
        return any(l.language == slot.language and l.teaches(difficulty) for l in tp.languages)
    return True


# ══════════════════════════════════════════════════════════════
#  STUDENT-FACING
# ══════════════════════════════════════════════════════════════

@slots_bp.get("")
def get_available_slots():
    language   = (request.args.get("language") or "").strip().title()
    difficulty = (request.args.get("difficulty") or "").strip().lower()
    tutor_id   = (request.args.get("tutor_id") or "").strip()

    try:
        q = DemoSlot.query.filter(
            DemoSlot.is_active.is_(True),
            DemoSlot.slot_start > bs.now_utc(),
            DemoSlot.booked_seats < DemoSlot.max_seats,
        )
        if tutor_id:
            q = q.filter(DemoSlot.tutor_id == tutor_id)
        if language:
            q = q.filter(or_(DemoSlot.language == language, DemoSlot.language.is_(None)))
        rows = q.order_by(DemoSlot.slot_start).limit(200).all()
        return jsonify([_public_slot(s) for s in rows if _slot_visible(s, difficulty)])
    except Exception:
        logger.exception("Failed to fetch available slots")
        return jsonify({"error": "Could not load slots."}), 500


@slots_bp.post("/<slot_id>/book")
@student_required
def book_slot(slot_id):
    user = current_user()
    try:
        student = bs.student_for(user)

        # Row lock: two students booking the last seat at once can't both succeed.
        slot = db.session.get(DemoSlot, slot_id, with_for_update=True)
        if not slot or not slot.is_active:
            return jsonify({"error": "Slot not found or inactive"}), 404
        if slot.booked_seats >= slot.max_seats:
            return jsonify({"error": "Slot is fully booked"}), 409
        if slot.slot_start <= bs.now_utc():
            return jsonify({"error": "Slot has already passed"}), 410

        tutor = slot.tutor
        if slot.tutor_id:
            tp = tutor.tutor_profile if tutor else None
            if not (tutor and tutor.is_active and tp and tp.status == "active"):
                return jsonify({"error": "This tutor is not available right now."}), 409

        mine = DemoBooking.query.filter_by(student_id=student.id, status="scheduled").all()
        if any(bs.is_active_booking(b) for b in mine):
            return jsonify({"error": "You already have an upcoming session. Cancel it first to book another."}), 409

        booking = DemoBooking(
            student_id=student.id, slot_id=slot.id, tutor_id=slot.tutor_id,
            booking_start=slot.slot_start, booking_end=slot.slot_end,
            meet_link=slot.meet_link, html_link=slot.html_link, status="scheduled",
        )
        db.session.add(booking)
        db.session.flush()                       # assigns booking.id

        meet_link = slot.meet_link
        if settings.MEETING_PROVIDER == "jitsi":
            meet_link = meeting_service.join_link(booking)
            booking.meet_link = meet_link

        slot.booked_seats += 1
        student.status = "demo_booked"
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Failed to book slot")
        return jsonify({"error": "Could not book this slot."}), 500

    _notify(student, tutor, slot, meet_link)     # an email failure never undoes a booking

    logger.info("Student %s booked slot %s", student.id, slot_id)
    return jsonify({
        "ok": True,
        "booking_id": booking.id,
        "join_path": f"/classroom/{booking.id}",
        "meet_link": meet_link,
        "language": slot.language,
        "tutor": {"id": tutor.id, "name": tutor.name} if tutor else None,
        "slot_start": slot.slot_start.isoformat(),
        "slot_end": slot.slot_end.isoformat(),
    }), 201


# ══════════════════════════════════════════════════════════════
#  ADMIN
# ══════════════════════════════════════════════════════════════

@slots_bp.get("/admin")
@admin_required
def admin_get_all_slots():
    try:
        out = []
        for s in DemoSlot.query.order_by(DemoSlot.slot_start).all():
            d = s.to_dict()
            d["tutor_name"] = s.tutor.name if s.tutor else None
            out.append(d)
        return jsonify(out)
    except Exception:
        logger.exception("Admin: failed to fetch all slots")
        return jsonify({"error": "Could not load slots."}), 500


@slots_bp.post("/admin")
@admin_required
def admin_create_slot():
    body = request.get_json(silent=True) or {}
    if not body.get("slot_start") or not body.get("slot_end"):
        return jsonify({"error": "slot_start and slot_end are required"}), 400

    try:
        start = bs.parse_dt(body["slot_start"])
        end   = bs.parse_dt(body["slot_end"])
        seats = max(1, int(body.get("max_seats", 1)))
        bs.validate_slot_times(start, end)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc) or "Invalid date or max_seats."}), 400

    tutor_id = body.get("tutor_id") or None
    language = (str(body.get("language") or "").strip().title()) or None
    if tutor_id:
        tutor = db.session.get(User, tutor_id)
        tp = tutor.tutor_profile if tutor else None
        if not (tutor and tutor.role == "tutor" and tp):
            return jsonify({"error": "Tutor not found."}), 400
        taught = {l.language for l in tp.languages}
        if language is None and len(taught) == 1:
            language = next(iter(taught))
        if language not in taught:
            return jsonify({"error": f"This tutor teaches: {', '.join(sorted(taught)) or 'no languages yet'}."}), 400
        if bs.tutor_has_conflict(tutor_id, start, end):
            return jsonify({"error": "This tutor already has a slot at that time."}), 409

    try:
        slot = bs.make_slot(tutor_id=tutor_id, language=language, start=start, end=end,
                            max_seats=seats, title=body.get("title", "Demo Session Slot"))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Failed to create slot")
        return jsonify({"error": "Could not create slot."}), 500

    logger.info("Admin created slot %s", slot.id)
    return jsonify({"ok": True, "slot_id": slot.id, "slot": slot.to_dict()}), 201


@slots_bp.patch("/admin/<slot_id>")
@admin_required
def admin_update_slot(slot_id):
    body = request.get_json(silent=True) or {}
    slot = db.session.get(DemoSlot, slot_id)
    if not slot:
        return jsonify({"error": "Slot not found."}), 404

    updates = {}
    try:
        if "is_active" in body:
            updates["is_active"] = bool(body["is_active"])
        if "max_seats" in body:
            seats = int(body["max_seats"])
            if seats < max(1, slot.booked_seats or 0):
                return jsonify({"error": "max_seats cannot be below the number of booked seats."}), 400
            updates["max_seats"] = seats
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid value."}), 400
    if not updates:
        return jsonify({"error": "Nothing to update."}), 400

    try:
        for k, v in updates.items():
            setattr(slot, k, v)
        db.session.commit()
        return jsonify({"ok": True, "updated": updates})
    except Exception:
        db.session.rollback()
        logger.exception("Failed to update slot")
        return jsonify({"error": "Could not update slot."}), 500


@slots_bp.delete("/admin/<slot_id>")
@admin_required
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
#  EMAILS
# ══════════════════════════════════════════════════════════════

def _notify(student, tutor, slot, meet_link):
    """Confirmation to the student and a heads-up to the tutor. Best effort."""
    from services.email_service import send_email

    local = slot.slot_start.astimezone(ZoneInfo(settings.CALENDAR_TIMEZONE))
    when  = f"{local.strftime('%A, %d %B %Y')} at {local.strftime('%I:%M %p')}"
    lang  = slot.language or student.language or "language"

    try:
        level = f"Level: {student.cefr_level} ({student.overall_score}/100)\n" if student.cefr_level else ""
        with_tutor = f"Tutor: {tutor.name}\n" if tutor else ""
        text = (
            f"Hi {student.name or 'there'},\n\n"
            f"Your {lang} session is booked!\n{with_tutor}{level}"
            f"When: {when}\n"
            f"Join here: {meet_link or 'Your teacher will share the link before the session.'}\n\n"
            f"The classroom opens 15 minutes before the start. Please be ready 5 minutes early!"
        )
        send_email(to=student.email, subject=f"Your {lang} session is confirmed! 🎓", text_body=text,
                   context_data={"meet_link": meet_link, "student_name": student.name})
    except Exception:
        logger.exception("Student confirmation email failed")

    if tutor:
        try:
            lvl = f" ({student.cefr_level})" if student.cefr_level else ""
            text = (f"Hi {tutor.name},\n\n{student.name or 'A student'}{lvl} booked your {lang} session.\n"
                    f"When: {when}\n\nOpen your tutor dashboard to see their quiz results before the session.")
            send_email(to=tutor.email, subject=f"New booking: {when}", text_body=text, to_name=tutor.name)
        except Exception:
            logger.exception("Tutor notification email failed")