"""
routes/tutors_public.py — what a student sees when choosing a tutor. No login needed.

  GET /tutors[?language=German&difficulty=beginner]    active tutors who teach that
  GET /tutors/<id>                                     one tutor's public profile

Only ACTIVE tutors appear. Emails, phone numbers and the private verification
note are never included (see TutorProfile.public_dict()).
"""
from flask import Blueprint, jsonify, request

from models.tables import DemoSlot, TutorProfile, User
from services import booking_service as bs

tutors_bp = Blueprint("tutors", __name__, url_prefix="/tutors")


def _next_open_slot(tutor_id: str):
    return (DemoSlot.query.filter(
        DemoSlot.tutor_id == tutor_id,
        DemoSlot.is_active.is_(True),
        DemoSlot.slot_start > bs.now_utc(),
        DemoSlot.booked_seats < DemoSlot.max_seats,
    ).order_by(DemoSlot.slot_start).first())


def _card(tp: TutorProfile) -> dict:
    d = tp.public_dict()
    nxt = _next_open_slot(tp.user_id)
    d["next_available"] = nxt.slot_start.isoformat() if nxt else None
    return d


def _active_tutors():
    return (TutorProfile.query
            .join(User, User.id == TutorProfile.user_id)
            .filter(TutorProfile.status == "active", User.is_active.is_(True)))


@tutors_bp.get("")
def list_tutors():
    language   = (request.args.get("language") or "").strip().title()
    difficulty = (request.args.get("difficulty") or "").strip().lower()

    out = []
    for tp in _active_tutors().all():
        if language or difficulty:
            match = [l for l in tp.languages
                     if (not language or l.language == language)
                     and (not difficulty or l.teaches(difficulty))]
            if not match:
                continue
        out.append(_card(tp))

    # tutors with the soonest open slot first, those with none last
    out.sort(key=lambda t: (t["next_available"] is None, t["next_available"] or ""))
    return jsonify(out)


@tutors_bp.get("/<tutor_id>")
def get_tutor(tutor_id):
    tp = _active_tutors().filter(TutorProfile.user_id == tutor_id).first()
    if not tp:
        return jsonify({"error": "Tutor not found."}), 404
    return jsonify(_card(tp))