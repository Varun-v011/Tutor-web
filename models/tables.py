"""
models/tables.py
────────────────
SQLAlchemy models for local PostgreSQL.

Accounts:  users (student | tutor | admin)  ->  student profile or tutor profile
Legacy:    admin_users stays until the new login is proven (then drop it).
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import JSONB

from extensions import db


def _uuid():
    return str(uuid.uuid4())


def _now():
    return datetime.now(timezone.utc)


# ══════════════════════════════════════════════════════════════
#  ACCOUNTS
# ══════════════════════════════════════════════════════════════

class User(db.Model):
    """Everyone who can log in. `role` decides which dashboard they get."""
    __tablename__ = "users"

    id            = db.Column(db.String, primary_key=True, default=_uuid)
    email         = db.Column(db.String(254), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=True)      # null until an invited user sets one
    name          = db.Column(db.String(120))
    phone         = db.Column(db.String(30), nullable=True)
    role          = db.Column(db.String(20), nullable=False, default="student", index=True)  # student | tutor | admin
    is_active     = db.Column(db.Boolean, nullable=False, default=True)
    created_at    = db.Column(db.DateTime(timezone=True), default=_now)
    last_login_at = db.Column(db.DateTime(timezone=True), nullable=True)

    student_profile = db.relationship("Student", back_populates="user", uselist=False)
    tutor_profile   = db.relationship(
        "TutorProfile", back_populates="user", uselist=False,
        foreign_keys="TutorProfile.user_id",
    )

    def public_dict(self):
        return {
            "id": self.id, "name": self.name, "email": self.email,
            "role": self.role, "phone": self.phone,
        }


class Student(db.Model):
    __tablename__ = "students"

    id               = db.Column(db.String,   primary_key=True, default=_uuid)
    user_id          = db.Column(db.String,   db.ForeignKey("users.id"), unique=True, nullable=True)  # null = quiz-only lead
    auth_user_id     = db.Column(db.String,   unique=True, nullable=True)   # legacy / Google OAuth
    name             = db.Column(db.String(120))
    email            = db.Column(db.String(254), nullable=False, index=True)
    password_hash    = db.Column(db.String(256), nullable=True)             # legacy; passwords now live on users
    phone            = db.Column(db.String(30),  nullable=True)
    language         = db.Column(db.String(60),  default="English")
    difficulty       = db.Column(db.String(20),  default="intermediate")
    learning_goal    = db.Column(db.Text,         nullable=True)
    cefr_level       = db.Column(db.String(3),    nullable=True)
    overall_score    = db.Column(db.Integer,      nullable=True)
    provider         = db.Column(db.String(30),   default="email")
    status           = db.Column(db.String(30),   default="signed_up")
    needs_onboarding = db.Column(db.Boolean,      default=True)
    created_at       = db.Column(db.DateTime(timezone=True), default=_now)

    user         = db.relationship("User", back_populates="student_profile")
    bookings     = db.relationship("DemoBooking", back_populates="student", lazy="dynamic")
    reset_tokens = db.relationship("PasswordResetToken", back_populates="student", lazy="dynamic")

    def to_dict(self):
        return {
            "id":               self.id,
            "user_id":          self.user_id,
            "auth_user_id":     self.auth_user_id,
            "name":             self.name,
            "email":            self.email,
            "phone":            self.phone,
            "language":         self.language,
            "difficulty":       self.difficulty,
            "learning_goal":    self.learning_goal,
            "cefr_level":       self.cefr_level,
            "overall_score":    self.overall_score,
            "provider":         self.provider,
            "status":           self.status,
            "needs_onboarding": self.needs_onboarding,
            "created_at":       self.created_at.isoformat() if self.created_at else None,
        }


# ══════════════════════════════════════════════════════════════
#  TUTORS
# ══════════════════════════════════════════════════════════════

class TutorProfile(db.Model):
    """
    Created when an admin invites a tutor. Verification is recorded here,
    but the proof documents themselves are collected and checked outside the site.
    """
    __tablename__ = "tutor_profiles"

    user_id            = db.Column(db.String, db.ForeignKey("users.id"), primary_key=True)

    # shown to students
    headline           = db.Column(db.String(160), nullable=True)     # one line, e.g. "CELTA-certified, 6 yrs exam prep"
    bio                = db.Column(db.Text, nullable=True)
    years_experience   = db.Column(db.Integer, nullable=True)
    teaching_approach  = db.Column(db.Text, nullable=True)
    timezone           = db.Column(db.String(60), default="Asia/Kolkata")

    # lifecycle
    status             = db.Column(db.String(20), nullable=False, default="invited", index=True)  # invited | active | paused | deactivated

    # verification (the badge is public, the note is private)
    verified_at        = db.Column(db.DateTime(timezone=True), nullable=True)
    verified_by        = db.Column(db.String, db.ForeignKey("users.id"), nullable=True)
    verification_note  = db.Column(db.Text, nullable=True)            # private: never return to students

    # safety
    conduct_accepted_at = db.Column(db.DateTime(timezone=True), nullable=True)

    created_at         = db.Column(db.DateTime(timezone=True), default=_now)

    user           = db.relationship("User", back_populates="tutor_profile", foreign_keys=[user_id])
    languages      = db.relationship("TutorLanguage", back_populates="tutor",
                                     cascade="all, delete-orphan", lazy="selectin")
    qualifications = db.relationship("TutorQualification", back_populates="tutor",
                                     cascade="all, delete-orphan", lazy="selectin")

    def public_dict(self):
        """What a student may see. Never includes verification_note or the email."""
        return {
            "id":               self.user_id,
            "name":             self.user.name if self.user else None,
            "headline":         self.headline,
            "bio":              self.bio,
            "years_experience": self.years_experience,
            "teaching_approach": self.teaching_approach,
            "timezone":         self.timezone,
            "verified":         self.verified_at is not None,
            "languages":        [l.to_dict() for l in self.languages],
            "qualifications":   [q.to_dict() for q in self.qualifications],
        }


class TutorLanguage(db.Model):
    """One row per language a tutor teaches, with the levels they teach it at."""
    __tablename__ = "tutor_languages"
    __table_args__ = (db.UniqueConstraint("tutor_id", "language", name="uq_tutor_language"),)

    id           = db.Column(db.String, primary_key=True, default=_uuid)
    tutor_id     = db.Column(db.String, db.ForeignKey("tutor_profiles.user_id"), nullable=False, index=True)
    language     = db.Column(db.String(60), nullable=False)               # English | German | Japanese | French
    proficiency  = db.Column(db.String(20), nullable=False, default="fluent")   # native | fluent | certified
    levels       = db.Column(db.String(80), nullable=False, default="beginner,intermediate,advanced")

    tutor = db.relationship("TutorProfile", back_populates="languages")

    def teaches(self, difficulty: str) -> bool:
        return difficulty.strip().lower() in [x.strip() for x in (self.levels or "").split(",")]

    def to_dict(self):
        return {
            "language":    self.language,
            "proficiency": self.proficiency,
            "levels":      [x.strip() for x in (self.levels or "").split(",") if x.strip()],
        }


class TutorQualification(db.Model):
    """Degrees, certificates and exam results. `verified` is set by an admin."""
    __tablename__ = "tutor_qualifications"

    id        = db.Column(db.String, primary_key=True, default=_uuid)
    tutor_id  = db.Column(db.String, db.ForeignKey("tutor_profiles.user_id"), nullable=False, index=True)
    language  = db.Column(db.String(60), nullable=True)                   # null = general (e.g. a TEFL certificate)
    kind      = db.Column(db.String(20), nullable=False, default="certificate")  # degree | certificate | exam
    title     = db.Column(db.String(160), nullable=False)                 # CELTA, JLPT N1, Goethe C2, DELF B2, M.A. Linguistics
    issuer    = db.Column(db.String(160), nullable=True)
    year      = db.Column(db.Integer, nullable=True)
    verified  = db.Column(db.Boolean, nullable=False, default=False)

    tutor = db.relationship("TutorProfile", back_populates="qualifications")

    def to_dict(self):
        return {
            "language": self.language, "kind": self.kind, "title": self.title,
            "issuer": self.issuer, "year": self.year, "verified": self.verified,
        }


# ══════════════════════════════════════════════════════════════
#  PASSWORD RESET / TUTOR INVITES
# ══════════════════════════════════════════════════════════════

class PasswordResetToken(db.Model):
    __tablename__ = "password_reset_tokens"

    id         = db.Column(db.String, primary_key=True, default=_uuid)
    student_id = db.Column(db.String, db.ForeignKey("students.id"), nullable=True)    # legacy
    user_id    = db.Column(db.String, db.ForeignKey("users.id"), nullable=True, index=True)
    purpose    = db.Column(db.String(10), nullable=False, default="reset")            # reset | invite
    token      = db.Column(db.String(128), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used       = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_now)

    student = db.relationship("Student", back_populates="reset_tokens")


# ══════════════════════════════════════════════════════════════
#  QUIZ
# ══════════════════════════════════════════════════════════════

class QuizAttempt(db.Model):
    __tablename__ = "quiz_attempts"

    id             = db.Column(db.String, primary_key=True, default=_uuid)
    student_id     = db.Column(db.String, db.ForeignKey("students.id"), nullable=False, index=True)
    language       = db.Column(db.String(60), nullable=False)
    difficulty     = db.Column(db.String(20), nullable=False)
    overall_score  = db.Column(db.Integer, nullable=False)
    cefr_level     = db.Column(db.String(3), nullable=False)
    pending_review = db.Column(db.Boolean, default=False)
    per_question   = db.Column(JSONB, nullable=True)
    created_at     = db.Column(db.DateTime(timezone=True), default=_now, index=True)


class QuizQuestionSet(db.Model):
    """5 pre-generated quiz questions per language+difficulty label."""
    __tablename__ = "quiz_questions"

    id           = db.Column(db.String, primary_key=True, default=_uuid)
    label        = db.Column(db.String(60), unique=True, nullable=False, index=True)  # e.g. 'french_beginner'
    language     = db.Column(db.String(60), nullable=False)
    difficulty   = db.Column(db.String(20), nullable=False)
    flow         = db.Column(db.String(20), nullable=False)   # 'cognate' | 'standard'
    questions    = db.Column(JSONB, nullable=False)           # array of 5 question dicts
    generated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_now)


# ══════════════════════════════════════════════════════════════
#  SLOTS & BOOKINGS
# ══════════════════════════════════════════════════════════════

class DemoSlot(db.Model):
    __tablename__ = "demo_slots"

    id                = db.Column(db.String, primary_key=True, default=_uuid)
    tutor_id          = db.Column(db.String, db.ForeignKey("users.id"), nullable=True, index=True)
    language          = db.Column(db.String(60), nullable=True)      # which language this slot teaches
    slot_start        = db.Column(db.DateTime(timezone=True), nullable=False)
    slot_end          = db.Column(db.DateTime(timezone=True), nullable=False)
    max_seats         = db.Column(db.Integer, default=1)
    booked_seats      = db.Column(db.Integer, default=0)
    is_active         = db.Column(db.Boolean, default=True)
    meet_link         = db.Column(db.Text,    nullable=True)
    html_link         = db.Column(db.Text,    nullable=True)
    calendar_event_id = db.Column(db.String,  nullable=True)
    created_at        = db.Column(db.DateTime(timezone=True), default=_now)

    tutor    = db.relationship("User", foreign_keys=[tutor_id])
    bookings = db.relationship("DemoBooking", back_populates="slot", lazy="dynamic")

    def to_dict(self):
        return {
            "id":                self.id,
            "tutor_id":          self.tutor_id,
            "language":          self.language,
            "slot_start":        self.slot_start.isoformat() if self.slot_start else None,
            "slot_end":          self.slot_end.isoformat()   if self.slot_end   else None,
            "max_seats":         self.max_seats,
            "booked_seats":      self.booked_seats,
            "is_active":         self.is_active,
            "meet_link":         self.meet_link,
            "html_link":         self.html_link,
            "calendar_event_id": self.calendar_event_id,
        }


class DemoBooking(db.Model):
    __tablename__ = "demo_bookings"

    id            = db.Column(db.String, primary_key=True, default=_uuid)
    student_id    = db.Column(db.String, db.ForeignKey("students.id"),        nullable=False)
    slot_id       = db.Column(db.String, db.ForeignKey("demo_slots.id"),       nullable=True)
    tutor_id      = db.Column(db.String, db.ForeignKey("users.id"), nullable=True, index=True)
    booking_start = db.Column(db.DateTime(timezone=True))
    booking_end   = db.Column(db.DateTime(timezone=True))
    meet_link     = db.Column(db.Text,   nullable=True)
    html_link     = db.Column(db.Text,   nullable=True)
    status        = db.Column(db.String(30), default="scheduled")
    created_at    = db.Column(db.DateTime(timezone=True), default=_now)

    student = db.relationship("Student",  back_populates="bookings")
    slot    = db.relationship("DemoSlot", back_populates="bookings")
    tutor   = db.relationship("User", foreign_keys=[tutor_id])

    def to_dict(self):
        return {
            "id":            self.id,
            "student_id":    self.student_id,
            "slot_id":       self.slot_id,
            "tutor_id":      self.tutor_id,
            "booking_start": self.booking_start.isoformat() if self.booking_start else None,
            "booking_end":   self.booking_end.isoformat()   if self.booking_end   else None,
            "meet_link":     self.meet_link,
            "html_link":     self.html_link,
            "status":        self.status,
        }


# ══════════════════════════════════════════════════════════════
#  CLASSES & ENROLLMENT
# ══════════════════════════════════════════════════════════════

class Class(db.Model):
    __tablename__ = "classes"

    id             = db.Column(db.String,  primary_key=True, default=_uuid)
    name           = db.Column(db.String(120), nullable=False)
    language       = db.Column(db.String(60),  nullable=False)
    level          = db.Column(db.String(30))
    instructor     = db.Column(db.String(120), default="TBD")
    description    = db.Column(db.Text,        nullable=True)
    schedule       = db.Column(db.String(120), nullable=False)
    start_date     = db.Column(db.Date,        nullable=True)
    max_seats      = db.Column(db.Integer,     default=20)
    enrolled_count = db.Column(db.Integer,     default=0)
    price          = db.Column(db.String(60),  default="Contact us")
    status         = db.Column(db.String(20),  default="upcoming")
    created_at     = db.Column(db.DateTime(timezone=True), default=_now)

    requests = db.relationship("EnrollmentRequest", back_populates="cls", lazy="dynamic")

    def to_dict(self):
        enrolled  = self.enrolled_count or 0
        max_seats = self.max_seats or 20
        return {
            "id":             self.id,
            "name":           self.name,
            "language":       self.language,
            "level":          self.level,
            "instructor":     self.instructor,
            "description":    self.description,
            "schedule":       self.schedule,
            "start_date":     self.start_date.isoformat() if self.start_date else None,
            "max_seats":      max_seats,
            "enrolled_count": enrolled,
            "enrolled":       enrolled,
            "available":      max(0, max_seats - enrolled),
            "pct_full":       round(enrolled / max_seats * 100) if max_seats else 0,
            "price":          self.price,
            "status":         self.status,
        }


class EnrollmentRequest(db.Model):
    __tablename__ = "enrollment_requests"

    id         = db.Column(db.String, primary_key=True, default=_uuid)
    class_id   = db.Column(db.String, db.ForeignKey("classes.id"), nullable=False)
    class_name = db.Column(db.String(120))
    name       = db.Column(db.String(120), nullable=False)
    email      = db.Column(db.String(254), nullable=False)
    phone      = db.Column(db.String(30),  nullable=True)
    message    = db.Column(db.Text,        nullable=True)
    status     = db.Column(db.String(20),  default="new")
    created_at = db.Column(db.DateTime(timezone=True), default=_now)

    cls = db.relationship("Class", back_populates="requests")

    def to_dict(self):
        return {
            "id":         self.id,
            "class_id":   self.class_id,
            "class_name": self.class_name,
            "name":       self.name,
            "email":      self.email,
            "phone":      self.phone,
            "message":    self.message,
            "status":     self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ══════════════════════════════════════════════════════════════
#  LEGACY / INFRASTRUCTURE
# ══════════════════════════════════════════════════════════════

class AdminUser(db.Model):
    """Legacy. Admins now live in `users` (role = admin). Drop this once the new login is proven."""
    __tablename__ = "admin_users"

    id            = db.Column(db.String,  primary_key=True, default=_uuid)
    email         = db.Column(db.String(254), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    created_at    = db.Column(db.DateTime(timezone=True), default=_now)


class EmailOutbox(db.Model):
    """Every outgoing email. Failed sends are retried by the outbox worker."""
    __tablename__ = "email_outbox"

    id              = db.Column(db.String, primary_key=True, default=_uuid)
    to_email        = db.Column(db.String(254), nullable=False)
    to_name         = db.Column(db.String(120), nullable=True)
    subject         = db.Column(db.String(255), nullable=False)
    text_body       = db.Column(db.Text, nullable=False)
    html_body       = db.Column(db.Text, nullable=True)
    status          = db.Column(db.String(20), default="pending", index=True)  # pending | sent | failed
    attempts        = db.Column(db.Integer, default=0)
    last_error      = db.Column(db.Text, nullable=True)
    next_attempt_at = db.Column(db.DateTime(timezone=True), default=_now, index=True)
    created_at      = db.Column(db.DateTime(timezone=True), default=_now)
    sent_at         = db.Column(db.DateTime(timezone=True), nullable=True)