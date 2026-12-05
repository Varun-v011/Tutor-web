"""
routes/quiz.py — migrated from Supabase to local PostgreSQL.
Same endpoints and response shapes. supabase_service replaced with direct SQLAlchemy saves.
"""
import logging
import uuid
from datetime import datetime

from flask import Blueprint, request, jsonify
from pydantic import ValidationError

from extensions import db, limiter
from models.lead import (
    QuizGenerateRequest,
    QuizSubmitRequest,
    QuizGenerateResponse,
    QuizSubmitResponse,
    GradedResult,
)
from models.tables import Student, DemoBooking, DemoSlot
from services import ai_service, google_calendar_service, email_service

logger  = logging.getLogger(__name__)
quiz_bp = Blueprint("quiz", __name__)

LANGUAGE_ALIASES = {
    "en": "English", "english": "English",
    "de": "German",  "german":  "German",
    "fr": "French",  "french":  "French",
    "jp": "Japanese","ja":      "Japanese", "japanese": "Japanese",
}


def _json_error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _extract_json_body():
    data = request.get_json(silent=True)
    if data is None:
        return None, _json_error(
            "Request body must be valid JSON with Content-Type: application/json"
        )
    return data, None


def _normalize_language(value: str) -> str:
    raw = (value or "").strip().lower()
    if raw in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[raw]
    raise ValueError(
        f"Unsupported language '{value}'. Use: en, de, fr, jp, "
        "or English, German, French, Japanese."
    )


# =============================================================================
#  GET /health
# =============================================================================

@quiz_bp.get("/health")
def health_check():
    from config.settings import settings
    return jsonify({
        "status":          "ok",
        "ai_provider":     settings.AI_PROVIDER,
        "email_provider":  settings.EMAIL_PROVIDER,
        "config_warnings": settings.validate(),
        "store":           ai_service.store_status(),
        "timestamp":       datetime.utcnow().isoformat() + "Z",
    }), 200


# =============================================================================
#  POST /generate-quiz
# =============================================================================

@quiz_bp.post("/generate-quiz")
@limiter.limit("30 per hour")
def generate_quiz():
    data, err = _extract_json_body()
    if err:
        return err

    try:
        req = QuizGenerateRequest(**data)
    except ValidationError as exc:
        return jsonify({"error": "Validation failed", "details": exc.errors()}), 422

    try:
        normalized_language = _normalize_language(req.language)
    except ValueError as exc:
        return _json_error(str(exc), 422)

    difficulty = (req.difficulty or "").strip().lower()

    try:
        questions = ai_service.get_questions(
            language=normalized_language,
            difficulty=difficulty,
        )
    except RuntimeError as exc:
        logger.error("Store not ready: %s", exc)
        return _json_error("Question store not ready. Contact support if this persists.", 503)
    except KeyError as exc:
        logger.error("Label missing from store: %s", exc)
        return _json_error(
            f"Questions not yet available for {normalized_language}/{difficulty}. "
            "Please try again shortly.", 503
        )
    except Exception as exc:
        logger.exception("Unexpected error in /generate-quiz")
        return _json_error(f"Internal server error: {exc}", 500)

    response = QuizGenerateResponse(
        questions=questions,
        language=normalized_language,
        difficulty=difficulty,
    )
    return jsonify(response.model_dump()), 200


# =============================================================================
#  POST /submit-quiz
# =============================================================================
@quiz_bp.post("/submit-quiz")
@limiter.limit("10 per hour")
def submit_quiz():
    data, err = _extract_json_body()
    if err:
        return err

    try:
        req = QuizSubmitRequest(**data)
    except ValidationError as exc:
        return jsonify({"error": "Validation failed", "details": exc.errors()}), 422

    try:
        normalized_language = _normalize_language(req.language)
    except ValueError as exc:
        return _json_error(str(exc), 422)

    difficulty = req.difficulty.strip().lower()
    logger.info(
        "submit-quiz: student='%s' email='%s' language='%s' difficulty='%s' answers=%d",
        req.student_name, req.student_email, normalized_language, difficulty, len(req.answers),
    )

    # ── Step 1: Grade (MCQ local, open answers via LLM) ────────────────────
    try:
        outcome = ai_service.grade_submission(
            language=normalized_language,
            difficulty=difficulty,
            answers=[
                {"question_id": a.question_id, "student_answer": a.student_answer}
                for a in req.answers
            ],
        )
    except EnvironmentError as exc:
        return _json_error(str(exc), 500)
    except ValueError as exc:
        return _json_error(f"Could not grade this quiz: {exc}", 502)
    except Exception as exc:
        logger.exception("Unexpected error during grading")
        return _json_error(f"Internal server error: {exc}", 500)

    graded: GradedResult = outcome["graded"]
    warnings, meet_link, event_info, email_sent = [], None, {}, False

    if graded.pending_review:
        warnings.append("Some written answers could not be auto-graded and are pending review.")

    # ── Steps 2–3: booking + email (only when a slot was chosen) ───────────
    if req.booking_start:
        try:
            event_info = google_calendar_service.create_event(
                student_email=req.student_email,
                student_name=req.student_name,
                language=normalized_language,
                start_dt=req.booking_start,
                graded_result=graded,
            )
            meet_link = event_info.get("meet_link")
        except FileNotFoundError as exc:
            msg = f"Calendar booking skipped — credentials missing: {exc}"
            logger.warning(msg)
            warnings.append(msg)
        except Exception as exc:
            msg = f"Calendar booking failed: {exc}"
            logger.error(msg)
            warnings.append(msg)

        try:
            email_sent = email_service.send_booking_confirmation(
                student_email=req.student_email,
                student_name=req.student_name,
                language=normalized_language,
                meet_link=meet_link,
                booking_start=req.booking_start,
                graded_result=graded,
            )
            if not email_sent:
                warnings.append("Email sending failed — check email service configuration.")
        except Exception as exc:
            warnings.append(f"Email exception: {exc}")
            logger.error("Email exception: %s", exc)

    # ── Step 4: Save to PostgreSQL ──────────────────────────────────────────
    try:
        student_id = _save_student(req, graded)
        if student_id and event_info:
            _save_booking(student_id, req, event_info)
    except Exception as exc:
        db.session.rollback()
        msg = f"Database save failed: {exc}"
        logger.error(msg)
        warnings.append(msg)

    # ── Step 5: Next-level questions on a perfect round ─────────────────────
    next_questions = None
    if outcome["promotion_eligible"]:
        try:
            next_questions = ai_service.get_questions(normalized_language, outcome["next_difficulty"])
        except Exception as exc:
            logger.warning("Could not load next-level questions: %s", exc)
            warnings.append("Next level unlocked, but questions failed to load — call /generate-quiz.")

    logger.info(
        "submit-quiz complete: score=%d cefr=%s promoted=%s meet=%s email=%s",
        graded.overall_score, graded.cefr_level,
        outcome["promotion_eligible"], bool(meet_link), email_sent,
    )

    response_data = QuizSubmitResponse(
        message=(
            "Quiz graded and session booked successfully."
            if req.booking_start else "Quiz graded successfully."
        ),
        graded_result=graded,
        meet_link=meet_link,
        booking_start=req.booking_start.isoformat() if req.booking_start else None,
        email_sent=email_sent,
        promotion_eligible=outcome["promotion_eligible"],
        next_difficulty=outcome["next_difficulty"],
        next_questions=next_questions,
        mastered_top_level=outcome["mastered_top_level"],
    ).model_dump()

    response_data["language"] = normalized_language
    if warnings:
        response_data["warnings"] = warnings
    return jsonify(response_data), 200
# =============================================================================
#  DB HELPERS  (replaces supabase_service.save_*)
# =============================================================================
_CEFR_ORDER = ["A1", "A2", "B1", "B2", "C1", "C2"]


def _cefr_rank(level) -> int:
    return _CEFR_ORDER.index(level) if level in _CEFR_ORDER else -1


def _save_student(req: QuizSubmitRequest, graded: GradedResult) -> str | None:
    """Upsert the student. Never lowers an already-earned CEFR level."""
    email = req.student_email.strip().lower()

    existing = Student.query.filter_by(email=email).first()
    if existing:
        if _cefr_rank(graded.cefr_level) >= _cefr_rank(existing.cefr_level):
            existing.cefr_level    = graded.cefr_level
            existing.overall_score = graded.overall_score
        existing.language   = req.language
        existing.difficulty = req.difficulty
        db.session.commit()
        return existing.id

    student = Student(
        id            = str(uuid.uuid4()),
        name          = req.student_name,
        email         = email,
        language      = req.language,
        difficulty    = req.difficulty,
        learning_goal = getattr(req, "learning_goal", None),
        cefr_level    = graded.cefr_level,
        overall_score = graded.overall_score,
        provider      = "quiz",
        status        = "signed_up",
        needs_onboarding = True,
    )
    db.session.add(student)
    db.session.commit()
    return student.id
def _save_booking(student_id: str, req: QuizSubmitRequest, event_info: dict) -> None:
    """Save the Google Calendar event as a DemoBooking row."""
    if not req.booking_start:
        return

    booking = DemoBooking(
        id            = str(uuid.uuid4()),
        student_id    = student_id,
        slot_id       = None,          # quiz-flow bookings have no slot
        booking_start = req.booking_start,
        booking_end   = None,
        meet_link     = event_info.get("meet_link"),
        html_link     = event_info.get("html_link"),
        status        = "scheduled",
    )
    db.session.add(booking)

    student = db.session.get(Student, student_id)
    if student:
        student.status = "demo_booked"

    db.session.commit()
