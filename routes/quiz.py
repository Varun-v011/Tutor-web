"""
routes/quiz.py — placement quiz.

  GET  /health
  POST /generate-quiz     questions for a language + difficulty
  POST /submit-quiz       grade, save the attempt, and (on a perfect round) return the next level

Booking is no longer part of the quiz: after the result the student books a slot
(POST /slots/<id>/book), which needs a login and records the tutor.
"""
import logging
from datetime import datetime

from flask import Blueprint, jsonify, request
from pydantic import ValidationError
from sqlalchemy import func

from extensions import db, limiter
from middleware import auth_guard
from models.lead import (
    GradedResult,
    QuizGenerateRequest,
    QuizGenerateResponse,
    QuizSubmitRequest,
    QuizSubmitResponse,
)
from models.tables import QuizAttempt, Student
from services import ai_service
from services import booking_service as bs

logger  = logging.getLogger(__name__)
quiz_bp = Blueprint("quiz", __name__)

LANGUAGE_ALIASES = {
    "en": "English", "english": "English",
    "de": "German",  "german":  "German",
    "fr": "French",  "french":  "French",
    "jp": "Japanese", "ja": "Japanese", "japanese": "Japanese",
}
_CEFR_ORDER = ["A1", "A2", "B1", "B2", "C1", "C2"]


def _json_error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _extract_json_body():
    data = request.get_json(silent=True)
    if data is None:
        return None, _json_error("Request body must be valid JSON with Content-Type: application/json")
    return data, None


def _normalize_language(value: str) -> str:
    raw = (value or "").strip().lower()
    if raw in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[raw]
    raise ValueError(f"Unsupported language '{value}'. Use: en, de, fr, jp, or English, German, French, Japanese.")


def _cefr_rank(level) -> int:
    return _CEFR_ORDER.index(level) if level in _CEFR_ORDER else -1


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
        language = _normalize_language(req.language)
    except ValueError as exc:
        return _json_error(str(exc), 422)

    difficulty = (req.difficulty or "").strip().lower()

    try:
        questions = ai_service.get_questions(language=language, difficulty=difficulty)
    except RuntimeError as exc:
        logger.error("Store not ready: %s", exc)
        return _json_error("Question store not ready. Contact support if this persists.", 503)
    except KeyError as exc:
        logger.error("Label missing from store: %s", exc)
        return _json_error(f"Questions not yet available for {language}/{difficulty}. Please try again shortly.", 503)
    except Exception:
        logger.exception("Unexpected error in /generate-quiz")
        return _json_error("Could not load the quiz. Please try again.", 500)

    # NOTE: correct_answer is still sent because the instant-feedback UI uses it.
    # Grading never trusts the browser: it uses the stored answer key server-side.
    return jsonify(QuizGenerateResponse(
        questions=questions, language=language, difficulty=difficulty,
    ).model_dump()), 200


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
        language = _normalize_language(req.language)
    except ValueError as exc:
        return _json_error(str(exc), 422)

    difficulty = req.difficulty.strip().lower()
    logger.info("submit-quiz: language=%s difficulty=%s answers=%d", language, difficulty, len(req.answers))

    # ── Grade (MCQs locally, open answers via LLM) ─────────────────────────
    try:
        outcome = ai_service.grade_submission(
            language=language,
            difficulty=difficulty,
            answers=[{"question_id": a.question_id, "student_answer": a.student_answer} for a in req.answers],
        )
    except EnvironmentError as exc:
        logger.error("Grading config error: %s", exc)
        return _json_error("Grading is not configured. Please contact support.", 500)
    except ValueError as exc:
        logger.error("Grading failed: %s", exc)
        return _json_error("Could not grade this quiz. Please try again.", 502)
    except Exception:
        logger.exception("Unexpected error during grading")
        return _json_error("Could not grade this quiz. Please try again.", 500)

    graded: GradedResult = outcome["graded"]
    warnings: list[str] = []
    if graded.pending_review:
        warnings.append("Some written answers could not be auto-graded and are pending review.")

    # ── Save the attempt ───────────────────────────────────────────────────
    saved, attempt_id = False, None
    try:
        saved, attempt_id = _save_result(req, graded, language, difficulty)
        if not saved:
            warnings.append("This email belongs to a registered account. Log in to save results to it.")
    except Exception:
        db.session.rollback()
        logger.exception("Saving quiz result failed")
        warnings.append("Your result could not be saved.")

    # ── Next level on a perfect round ──────────────────────────────────────
    next_questions = None
    if outcome["promotion_eligible"]:
        try:
            next_questions = ai_service.get_questions(language, outcome["next_difficulty"])
        except Exception:
            logger.exception("Could not load next-level questions")
            warnings.append("Next level unlocked, but its questions failed to load. Please try again.")

    logger.info("submit-quiz done: score=%d cefr=%s saved=%s promoted=%s",
                graded.overall_score, graded.cefr_level, saved, outcome["promotion_eligible"])

    response = QuizSubmitResponse(
        message="Quiz graded successfully.",
        graded_result=graded,
        promotion_eligible=outcome["promotion_eligible"],
        next_difficulty=outcome["next_difficulty"],
        next_questions=next_questions,
        mastered_top_level=outcome["mastered_top_level"],
    ).model_dump()

    response["language"]   = language
    response["saved"]      = saved
    response["attempt_id"] = attempt_id
    if warnings:
        response["warnings"] = warnings
    return jsonify(response), 200


# =============================================================================
#  DB helper
# =============================================================================

def _save_result(req: QuizSubmitRequest, graded: GradedResult, language: str, difficulty: str):
    """
    Save the attempt and update the student's headline level.
    Returns (saved, attempt_id). saved=False means the email belongs to a registered
    account and the caller is not logged in as that account, so nothing was written.
    """
    user  = auth_guard.jwt_user()
    email = req.student_email.strip().lower()

    if user and user.role == "student":
        student = bs.student_for(user)                    # logged in: always their own profile
    else:
        student = (Student.query.filter(func.lower(Student.email) == email)
                   .order_by(Student.created_at.desc()).first())
        if student and student.user_id:
            return False, None                            # registered account: only its owner may write
        if not student:
            student = Student(
                name=req.student_name, email=email, provider="quiz",
                status="signed_up", needs_onboarding=True,
                learning_goal=getattr(req, "learning_goal", None),
            )
            db.session.add(student)
            db.session.flush()

    # Headline level: never lower it within the same language; switching language replaces it
    same_language = (student.language == language)
    if (not same_language) or _cefr_rank(graded.cefr_level) >= _cefr_rank(student.cefr_level):
        student.cefr_level    = graded.cefr_level
        student.overall_score = graded.overall_score
    student.language   = language
    student.difficulty = difficulty
    if getattr(req, "learning_goal", None) and not student.learning_goal:
        student.learning_goal = req.learning_goal

    attempt = QuizAttempt(
        student_id=student.id, language=language, difficulty=difficulty,
        overall_score=graded.overall_score, cefr_level=graded.cefr_level,
        pending_review=graded.pending_review, per_question=graded.per_question,
    )
    db.session.add(attempt)
    db.session.commit()
    return True, attempt.id