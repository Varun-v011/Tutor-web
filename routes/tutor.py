"""
routes/tutor.py — everything a logged-in tutor's dashboard needs.

  GET    /tutor/dashboard                  today's sessions, next session, counts
  GET    /tutor/profile                    own profile (+ status and verification badge)
  PATCH  /tutor/profile                    headline, bio, years, approach, timezone, languages
  GET    /tutor/bookings?scope=            upcoming | past | all   (with each student's level)
  PATCH  /tutor/bookings/<id>              {"status": "completed" | "no_show"}
  GET    /tutor/students                   students this tutor has been booked with
  GET    /tutor/students/<id>              one student + quiz history
  GET    /tutor/slots                      own upcoming slots
  POST   /tutor/slots                      create a slot   {slot_start, slot_end, language, max_seats}
  PATCH  /tutor/slots/<id>                 {"is_active": false}
  DELETE /tutor/slots/<id>                 only when nobody has booked it

Tutors can create slots only once an admin has set their status to "active".
Qualifications and the verified badge are managed by admins only.
"""
import logging

from flask import Blueprint, jsonify, request

from extensions import db
from middleware.auth_guard import current_user, tutor_required
from models.tables import DemoBooking, DemoSlot, QuizAttempt, Student
from routes.admin_tutors import _apply_profile
from services import booking_service as bs

logger   = logging.getLogger(__name__)
tutor_bp = Blueprint("tutor", __name__, url_prefix="/tutor")

# Fields a tutor may edit themselves
SELF_EDITABLE = ("headline", "bio", "years_experience", "teaching_approach", "timezone", "languages")


def _profile():
    return current_user().tutor_profile


def _own_bookings():
    user = current_user()
    return (DemoBooking.query.filter(DemoBooking.tutor_id == user.id)
            .order_by(DemoBooking.booking_start).all())


def _split(bookings):
    now = bs.now_utc()
    upcoming = [b for b in bookings if bs.is_active_booking(b, now)]
    past     = [b for b in bookings if b not in upcoming]
    past.reverse()
    return upcoming, past


def _own_view(tp, user) -> dict:
    data = tp.public_dict()
    data.update({
        "email": user.email, "phone": user.phone, "status": tp.status,
        "conduct_accepted": tp.conduct_accepted_at is not None,
    })
    return data


# ── dashboard / profile ───────────────────────────────────────────────────────

@tutor_bp.get("/dashboard")
@tutor_required
def dashboard():
    upcoming, past = _split(_own_bookings())
    today = bs.now_utc().date()
    return jsonify({
        "ok": True,
        "status": _profile().status,
        "next_session": bs.booking_dict(upcoming[0], "tutor") if upcoming else None,
        "today": [bs.booking_dict(b, "tutor") for b in upcoming if b.booking_start.date() == today],
        "upcoming_count": len(upcoming),
        "completed_count": sum(1 for b in past if b.status == "completed"),
        "open_slots": DemoSlot.query.filter(
            DemoSlot.tutor_id == current_user().id, DemoSlot.is_active.is_(True),
            DemoSlot.slot_start > bs.now_utc(),
        ).count(),
    })


@tutor_bp.get("/profile")
@tutor_required
def get_profile():
    return jsonify(_own_view(_profile(), current_user()))


@tutor_bp.patch("/profile")
@tutor_required
def update_profile():
    tp   = _profile()
    data = {k: v for k, v in (request.get_json(silent=True) or {}).items() if k in SELF_EDITABLE}
    if not data:
        return jsonify({"error": "Nothing to update."}), 400
    try:
        _apply_profile(tp, data)
        db.session.commit()
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Tutor profile update failed")
        return jsonify({"error": "Could not update your profile."}), 500
    return jsonify({"ok": True, "profile": _own_view(tp, current_user())})


# ── sessions ──────────────────────────────────────────────────────────────────

@tutor_bp.get("/bookings")
@tutor_required
def bookings():
    upcoming, past = _split(_own_bookings())
    scope = request.args.get("scope", "all")
    items = upcoming if scope == "upcoming" else past if scope == "past" else upcoming + past
    return jsonify([bs.booking_dict(b, "tutor") for b in items])


@tutor_bp.patch("/bookings/<booking_id>")
@tutor_required
def mark_booking(booking_id):
    user = current_user()
    b = db.session.get(DemoBooking, booking_id)
    if not b or b.tutor_id != user.id:
        return jsonify({"error": "Booking not found."}), 404

    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("completed", "no_show"):
        return jsonify({"error": "status must be completed or no_show."}), 400
    if b.status != "scheduled":
        return jsonify({"error": f"This session is already {b.status}."}), 409
    if b.booking_start > bs.now_utc():
        return jsonify({"error": "You can only mark a session once it has started."}), 409

    try:
        b.status = status
        if b.student:
            b.student.status = "demo_completed" if status == "completed" else "demo_no_show"
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Mark booking failed")
        return jsonify({"error": "Could not update the session."}), 500
    return jsonify({"ok": True, "booking": bs.booking_dict(b, "tutor")})


# ── students ──────────────────────────────────────────────────────────────────

@tutor_bp.get("/students")
@tutor_required
def students():
    by_student: dict[str, list[DemoBooking]] = {}
    for b in _own_bookings():
        by_student.setdefault(b.student_id, []).append(b)

    out = []
    for sid, rows in by_student.items():
        s = db.session.get(Student, sid)
        if not s:
            continue
        done = [b for b in rows if b.status == "completed"]
        out.append({
            "id": s.id, "name": s.name, "language": s.language,
            "cefr_level": s.cefr_level, "learning_goal": s.learning_goal,
            "sessions_booked": len(rows), "sessions_completed": len(done),
            "last_session": rows[-1].booking_start.isoformat(),
        })
    out.sort(key=lambda x: x["last_session"], reverse=True)
    return jsonify(out)


@tutor_bp.get("/students/<student_id>")
@tutor_required
def student_detail(student_id):
    user = current_user()
    shared = DemoBooking.query.filter_by(tutor_id=user.id, student_id=student_id).count()
    s = db.session.get(Student, student_id)
    if not s or not shared:            # tutors only see students they are booked with
        return jsonify({"error": "Student not found."}), 404

    attempts = (QuizAttempt.query.filter_by(student_id=s.id)
                .order_by(QuizAttempt.created_at.desc()).limit(20).all())
    return jsonify({
        "id": s.id, "name": s.name, "language": s.language, "difficulty": s.difficulty,
        "cefr_level": s.cefr_level, "learning_goal": s.learning_goal,
        "quiz_history": [bs.attempt_summary(a) for a in attempts],
    })


# ── own availability ──────────────────────────────────────────────────────────

@tutor_bp.get("/slots")
@tutor_required
def my_slots():
    slots = (DemoSlot.query
             .filter(DemoSlot.tutor_id == current_user().id, DemoSlot.slot_start > bs.now_utc())
             .order_by(DemoSlot.slot_start).all())
    return jsonify([s.to_dict() for s in slots])


@tutor_bp.post("/slots")
@tutor_required
def create_slot():
    user = current_user()
    tp   = _profile()
    if tp.status != "active":
        return jsonify({"error": "Your account is not active yet. An admin needs to activate it first."}), 403

    data = request.get_json(silent=True) or {}
    if not data.get("slot_start") or not data.get("slot_end"):
        return jsonify({"error": "slot_start and slot_end are required."}), 400

    try:
        start = bs.parse_dt(data["slot_start"])
        end   = bs.parse_dt(data["slot_end"])
        seats = max(1, int(data.get("max_seats", 1)))
        bs.validate_slot_times(start, end)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc) or "Invalid date or seat count."}), 400

    # the language must be one the tutor teaches
    taught = {l.language for l in tp.languages}
    language = (str(data.get("language") or "").strip().title()) or None
    if language is None and len(taught) == 1:
        language = next(iter(taught))
    if language not in taught:
        return jsonify({"error": f"Choose one of your languages: {', '.join(sorted(taught)) or 'none set yet'}."}), 400

    if bs.tutor_has_conflict(user.id, start, end):
        return jsonify({"error": "You already have a slot that overlaps this time."}), 409

    try:
        slot = bs.make_slot(tutor_id=user.id, language=language, start=start, end=end,
                            max_seats=seats, title=f"{language} session — {user.name}")
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Tutor create slot failed")
        return jsonify({"error": "Could not create the slot."}), 500
    return jsonify({"ok": True, "slot": slot.to_dict()}), 201


def _own_slot(slot_id):
    slot = db.session.get(DemoSlot, slot_id)
    return slot if (slot and slot.tutor_id == current_user().id) else None


@tutor_bp.patch("/slots/<slot_id>")
@tutor_required
def update_slot(slot_id):
    slot = _own_slot(slot_id)
    if not slot:
        return jsonify({"error": "Slot not found."}), 404
    data = request.get_json(silent=True) or {}
    if "is_active" not in data:
        return jsonify({"error": "Nothing to update."}), 400
    slot.is_active = bool(data["is_active"])
    db.session.commit()
    return jsonify({"ok": True, "slot": slot.to_dict()})


@tutor_bp.delete("/slots/<slot_id>")
@tutor_required
def delete_slot(slot_id):
    slot = _own_slot(slot_id)
    if not slot:
        return jsonify({"error": "Slot not found."}), 404
    if (slot.booked_seats or 0) > 0:
        return jsonify({"error": "This slot has bookings. Deactivate it instead, and contact the students."}), 409
    try:
        if slot.calendar_event_id:
            try:
                from services.google_calendar_service import delete_slot_event
                delete_slot_event(slot.calendar_event_id)
            except Exception as exc:
                logger.warning("Could not delete calendar event %s: %s", slot.calendar_event_id, exc)
        db.session.delete(slot)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Delete slot failed")
        return jsonify({"error": "Could not delete the slot."}), 500
    return jsonify({"ok": True})