"""
routes/admin_tutors.py — admin manages tutors.

  POST   /admin/tutors                       invite a tutor (emails a set-password link)
  GET    /admin/tutors[?status=active]       list
  GET    /admin/tutors/<id>                  full detail (includes the private verification note)
  PATCH  /admin/tutors/<id>                  edit profile, languages, qualifications,
                                             status, verified flag, verification note
  POST   /admin/tutors/<id>/resend-invite    new invite link (only before the password is set)

Tutor status: invited -> active -> paused / deactivated.
A tutor can log in after setting a password, but is only bookable once an admin sets "active".
"""
import logging
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from extensions import db
from middleware.auth_guard import admin_required, current_user
from models.tables import TutorLanguage, TutorProfile, TutorQualification, User
from services import account_service as acct

logger = logging.getLogger(__name__)
admin_tutors_bp = Blueprint("admin_tutors", __name__, url_prefix="/admin/tutors")

STATUSES      = {"invited", "active", "paused", "deactivated"}
LANGUAGES     = {"english": "English", "german": "German", "japanese": "Japanese", "french": "French"}
PROFICIENCIES = {"native", "fluent", "certified"}
LEVELS        = ["beginner", "intermediate", "advanced"]
QUAL_KINDS    = {"degree", "certificate", "exam"}


# ── helpers ───────────────────────────────────────────────────────────────────

def _admin_view(user: User) -> dict:
    tp = user.tutor_profile
    data = {
        "id": user.id, "name": user.name, "email": user.email, "phone": user.phone,
        "is_active": user.is_active,
        "has_password": user.password_hash is not None,
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
    if tp:
        data.update(tp.public_dict())
        data.update({
            "status": tp.status,
            "verified_at": tp.verified_at.isoformat() if tp.verified_at else None,
            "verification_note": tp.verification_note,          # private: admin only
            "conduct_accepted_at": tp.conduct_accepted_at.isoformat() if tp.conduct_accepted_at else None,
        })
    return data


def _get_tutor(tutor_id: str):
    user = db.session.get(User, tutor_id)
    return user if (user and user.role == "tutor" and user.tutor_profile) else None


def _clean_languages(items) -> list[dict]:
    if not isinstance(items, list):
        raise ValueError("languages must be a list.")
    out = {}
    for item in items:
        lang = LANGUAGES.get(str(item.get("language", "")).strip().lower())
        if not lang:
            raise ValueError(f"Unsupported language. Use: {', '.join(LANGUAGES.values())}.")
        prof = str(item.get("proficiency", "fluent")).strip().lower()
        if prof not in PROFICIENCIES:
            raise ValueError("proficiency must be native, fluent or certified.")
        raw = item.get("levels", LEVELS)
        raw = raw.split(",") if isinstance(raw, str) else raw
        levels = [l for l in LEVELS if l in {str(x).strip().lower() for x in raw}]
        if not levels:
            raise ValueError(f"Pick at least one level for {lang}.")
        out[lang] = {"language": lang, "proficiency": prof, "levels": ",".join(levels)}
    return list(out.values())


def _clean_qualifications(items) -> list[dict]:
    if not isinstance(items, list):
        raise ValueError("qualifications must be a list.")
    out = []
    for item in items:
        title = str(item.get("title", "")).strip()
        if not title:
            raise ValueError("Each qualification needs a title.")
        kind = str(item.get("kind", "certificate")).strip().lower()
        if kind not in QUAL_KINDS:
            raise ValueError("kind must be degree, certificate or exam.")
        lang = item.get("language")
        if lang:
            lang = LANGUAGES.get(str(lang).strip().lower())
            if not lang:
                raise ValueError("Unsupported language in a qualification.")
        year = item.get("year")
        out.append({
            "language": lang or None, "kind": kind, "title": title[:160],
            "issuer": (str(item["issuer"]).strip()[:160] or None) if item.get("issuer") else None,
            "year": int(year) if year not in (None, "") else None,
            "verified": bool(item.get("verified", False)),
        })
    return out


def _apply_profile(tp: TutorProfile, data: dict) -> None:
    """Copy editable profile fields from the request. Raises ValueError/TypeError on bad input."""
    for field in ("headline", "bio", "teaching_approach", "timezone"):
        if field in data:
            val = data[field]
            tp.__setattr__(field, (str(val).strip() or None) if val is not None else None)
    if "headline" in data and tp.headline:
        tp.headline = tp.headline[:160]
    if "years_experience" in data:
        v = data["years_experience"]
        tp.years_experience = int(v) if v not in (None, "") else None

    if "languages" in data:
        rows = _clean_languages(data["languages"])
        tp.languages.clear()
        db.session.flush()          # delete old rows first so the unique key isn't hit
        for r in rows:
            tp.languages.append(TutorLanguage(**r))

    if "qualifications" in data:
        rows = _clean_qualifications(data["qualifications"])
        tp.qualifications.clear()
        db.session.flush()
        for r in rows:
            tp.qualifications.append(TutorQualification(**r))


# ── routes ────────────────────────────────────────────────────────────────────

@admin_tutors_bp.post("")
@admin_required
def invite_tutor():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    try:
        email = acct.normalize_email(data.get("email"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not name:
        return jsonify({"error": "Tutor name is required."}), 400

    existing = User.query.filter_by(email=email).first()
    if existing:
        return jsonify({"error": f"A {existing.role} account with this email already exists."}), 409

    try:
        user = User(email=email, name=name[:120], role="tutor", password_hash=None,
                    phone=(str(data["phone"]).strip()[:30] if data.get("phone") else None))
        db.session.add(user)
        db.session.flush()

        tp = TutorProfile(user_id=user.id, status="invited")
        db.session.add(tp)
        db.session.flush()
        _apply_profile(tp, data)

        raw = acct.create_link_token(user, "invite")
        db.session.commit()
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Invite tutor failed")
        return jsonify({"error": "Could not create the tutor."}), 500

    url, sent = acct.send_link_email(user, raw, "invite")
    logger.info("Tutor invited: %s (email delivered now: %s)", email, sent)
    # invite_url is returned to the admin so the link can be shared by hand if email is down
    return jsonify({"ok": True, "tutor": _admin_view(user), "invite_url": url, "email_sent": sent}), 201


@admin_tutors_bp.get("")
@admin_required
def list_tutors():
    q = User.query.filter_by(role="tutor")
    status = request.args.get("status")
    if status in STATUSES:
        q = q.join(TutorProfile, TutorProfile.user_id == User.id).filter(TutorProfile.status == status)
    users = q.order_by(User.created_at.desc()).all()
    return jsonify([_admin_view(u) for u in users if u.tutor_profile])


@admin_tutors_bp.get("/<tutor_id>")
@admin_required
def get_tutor(tutor_id):
    user = _get_tutor(tutor_id)
    if not user:
        return jsonify({"error": "Tutor not found."}), 404
    return jsonify(_admin_view(user))


@admin_tutors_bp.patch("/<tutor_id>")
@admin_required
def update_tutor(tutor_id):
    user = _get_tutor(tutor_id)
    if not user:
        return jsonify({"error": "Tutor not found."}), 404

    data  = request.get_json(silent=True) or {}
    tp    = user.tutor_profile
    actor = current_user()

    try:
        if "name" in data:
            name = str(data["name"] or "").strip()
            if not name:
                raise ValueError("Name cannot be empty.")
            user.name = name[:120]
        if "phone" in data:
            user.phone = (str(data["phone"]).strip()[:30] or None) if data["phone"] else None

        if "status" in data:
            status = data["status"]
            if status not in STATUSES:
                raise ValueError(f"status must be one of: {', '.join(sorted(STATUSES))}.")
            if status == "active" and not user.password_hash:
                raise ValueError("This tutor has not set a password yet.")
            tp.status = status
            user.is_active = status != "deactivated"

        if "verified" in data:
            if data["verified"]:
                tp.verified_at = tp.verified_at or datetime.now(timezone.utc)
                tp.verified_by = actor.id if actor else None
            else:
                tp.verified_at = None
                tp.verified_by = None
        if "verification_note" in data:
            tp.verification_note = (str(data["verification_note"]).strip() or None) if data["verification_note"] else None

        _apply_profile(tp, data)
        db.session.commit()
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Update tutor failed")
        return jsonify({"error": "Could not update the tutor."}), 500

    return jsonify({"ok": True, "tutor": _admin_view(user)})


@admin_tutors_bp.post("/<tutor_id>/resend-invite")
@admin_required
def resend_invite(tutor_id):
    user = _get_tutor(tutor_id)
    if not user:
        return jsonify({"error": "Tutor not found."}), 404
    if user.password_hash:
        return jsonify({"error": "This tutor already set a password. Use password reset instead."}), 409

    try:
        raw = acct.create_link_token(user, "invite")
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Resend invite failed")
        return jsonify({"error": "Could not create a new invite."}), 500

    url, sent = acct.send_link_email(user, raw, "invite")
    return jsonify({"ok": True, "invite_url": url, "email_sent": sent})