"""
services/email_service.py
──────────────────────────
Transactional email delivery — two providers supported:

  "gmail"   — Uses stdlib smtplib + SSL. Requires a Gmail App Password.
              No external dependencies. Great for personal tutors.

  "resend"  — Uses the Resend API (https://resend.com).
              Supports custom domains & higher deliverability.

Set EMAIL_PROVIDER in .env to switch between them.

Public API:
  send_booking_confirmation(student_email, student_name, language,
                            meet_link, booking_start, graded_result)
    → bool   True if sent successfully, False on error.
"""

import html as _html
import logging
import os
import re
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from config.settings import settings
from extensions import db
from models.lead import GradedResult
from models.tables import EmailOutbox

logger = logging.getLogger(__name__)

MAX_ATTEMPTS     = 5
BACKOFF_MINUTES  = [1, 5, 15, 60, 240]   # delay after attempt 1, 2, 3, ...
SMTP_TIMEOUT     = 15

# ── Email template builder ────────────────────────────────────────────────────

def _build_email_content(
    student_name: str,
    language: str,
    meet_link: Optional[str],
    booking_start: Optional[datetime],
    graded_result: Optional[GradedResult],
    tutor_name: str,
) -> tuple[str, str]:
    """
    Build plain-text and HTML versions of the booking confirmation email.

    Returns:
        (plain_text, html_body) as a tuple of strings.
    """
    # Format the booking time nicely
    time_str = (
        booking_start.strftime("%A, %B %d %Y at %I:%M %p (%Z)")
        if booking_start
        else "as scheduled"
    )

    # Score section — only shown when a grading result is available
    if graded_result:
        score_section_plain = (
            f"\n📊 YOUR QUIZ RESULTS\n"
            f"{'─' * 40}\n"
            f"  Overall Score  : {graded_result.overall_score}/100\n"
            f"  CEFR Level     : {graded_result.cefr_level}\n"
            f"  Key Strengths  : {', '.join(graded_result.strengths)}\n"
            f"  Focus Areas    : {', '.join(graded_result.weaknesses)}\n"
            f"\n  💡 {graded_result.recommendation}\n"
        )
        score_section_html = f"""
        <div style="background:#f8f6f0;border-left:4px solid #C9973A;padding:16px;margin:20px 0;border-radius:0 8px 8px 0;">
          <h3 style="margin:0 0 12px;color:#0D1B2A;font-size:15px;">📊 Your Quiz Results</h3>
          <table style="font-size:14px;color:#374151;width:100%;">
            <tr><td style="padding:3px 0;font-weight:600;width:140px;">Overall Score</td>
                <td>{graded_result.overall_score}/100</td></tr>
            <tr><td style="padding:3px 0;font-weight:600;">CEFR Level</td>
                <td><strong>{graded_result.cefr_level}</strong></td></tr>
            <tr><td style="padding:3px 0;font-weight:600;vertical-align:top;">Strengths</td>
                <td>{"<br>".join("✅ " + s for s in graded_result.strengths)}</td></tr>
            <tr><td style="padding:3px 0;font-weight:600;vertical-align:top;">Focus Areas</td>
                <td>{"<br>".join("🎯 " + w for w in graded_result.weaknesses)}</td></tr>
          </table>
          <p style="margin:12px 0 0;font-size:13px;color:#6B7280;font-style:italic;">
            💡 {graded_result.recommendation}
          </p>
        </div>
        """
    else:
        score_section_plain = ""
        score_section_html  = ""

    # Meet link block
    meet_block_plain = (
        f"\n🎥 JOIN YOUR SESSION\n"
        f"{'─' * 40}\n"
        f"  {meet_link}\n"
        if meet_link
        else "\n  Your teacher will share the join link before the session.\n"
    )
    meet_block_html = (
        f"""
        <div style="text-align:center;margin:24px 0;">
          <a href="{meet_link}"
             style="background:#0D1B2A;color:white;text-decoration:none;
                    padding:14px 32px;border-radius:10px;font-weight:600;
                    font-size:15px;display:inline-block;">
            🎥 Join Google Meet
          </a>
        </div>
        """
        if meet_link
        else "<p style='color:#6B7280;text-align:center;'>Your teacher will share the join link before the session.</p>"
    )

    # ── Plain text ────────────────────────────────────────────────────────────
    plain = f"""Hello {student_name},

Your {language} tutoring session is confirmed! 🎉

📅 DATE & TIME
{'─' * 40}
  {time_str}
{meet_block_plain}
{score_section_plain}
If you need to reschedule or have any questions, simply reply to this email.

See you soon!
{tutor_name}

──────────────────────────────────────
This email was sent by the Lingua Tutor platform.
"""

    # ── HTML ──────────────────────────────────────────────────────────────────
    html = f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
</head>
<body style="margin:0;padding:0;background:#F5F0E8;font-family:'Outfit',Arial,sans-serif;">

  <table width="100%" cellpadding="0" cellspacing="0">
  <tr><td align="center" style="padding:32px 16px;">
  <table width="600" cellpadding="0" cellspacing="0"
         style="max-width:600px;width:100%;background:white;
                border-radius:16px;overflow:hidden;
                box-shadow:0 4px 24px rgba(0,0,0,0.08);">

    <!-- Header -->
    <tr><td style="background:#0D1B2A;padding:28px 32px;text-align:center;">
      <h1 style="margin:0;color:white;font-size:22px;font-weight:700;letter-spacing:0.5px;">
        Lingua<span style="color:#C9973A;">.</span>
      </h1>
      <p style="margin:6px 0 0;color:rgba(255,255,255,0.5);font-size:12px;
                text-transform:uppercase;letter-spacing:1.5px;">
        Language Tutoring
      </p>
    </td></tr>

    <!-- Body -->
    <tr><td style="padding:32px;">
      <h2 style="margin:0 0 6px;color:#0D1B2A;font-size:20px;">
        Your session is confirmed! 🎉
      </h2>
      <p style="margin:0 0 20px;color:#6B7280;font-size:14px;">
        Hello <strong>{student_name}</strong>, here are your booking details for your
        <strong>{language}</strong> lesson.
      </p>

      <!-- Session time -->
      <div style="background:#F5F0E8;border-radius:10px;padding:16px;margin-bottom:16px;">
        <p style="margin:0;font-size:13px;color:#9CA3AF;text-transform:uppercase;
                  letter-spacing:1px;font-weight:600;">📅 Session Time</p>
        <p style="margin:6px 0 0;font-size:16px;font-weight:700;color:#0D1B2A;">
          {time_str}
        </p>
      </div>

      {meet_block_html}
      {score_section_html}

      <hr style="border:none;border-top:1px solid #EDE6D9;margin:24px 0;"/>
      <p style="margin:0;font-size:13px;color:#9CA3AF;text-align:center;">
        Questions? Reply directly to this email.
      </p>
    </td></tr>

    <!-- Footer -->
    <tr><td style="background:#F5F0E8;padding:20px 32px;text-align:center;">
      <p style="margin:0;font-size:12px;color:#9CA3AF;">
        Sent by <strong style="color:#0D1B2A;">{tutor_name}</strong> via Lingua Tutor
      </p>
    </td></tr>

  </table>
  </td></tr>
  </table>

</body>
</html>
"""
    return plain, html
# ── Providers (raise on failure; the outbox records the error) ────────────────

def _send_via_gmail(to_email, to_name, subject, plain, html) -> None:
    if not settings.GMAIL_SENDER or not settings.GMAIL_APP_PASSWORD:
        raise RuntimeError("GMAIL_SENDER / GMAIL_APP_PASSWORD not configured")

    msg = MIMEMultipart("alternative")
    msg["Subject"]  = subject
    msg["From"]     = f"{settings.TUTOR_NAME} <{settings.GMAIL_SENDER}>"
    msg["To"]       = f"{to_name} <{to_email}>" if to_name else to_email
    msg["Reply-To"] = settings.TUTOR_EMAIL or settings.GMAIL_SENDER
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html,  "html",  "utf-8"))

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=SMTP_TIMEOUT) as server:
        server.ehlo()
        server.starttls()
        server.login(settings.GMAIL_SENDER, settings.GMAIL_APP_PASSWORD)
        server.sendmail(settings.GMAIL_SENDER, [to_email], msg.as_string())


def _send_via_resend(to_email, to_name, subject, plain, html) -> None:
    if not settings.RESEND_API_KEY:
        raise RuntimeError("RESEND_API_KEY not configured")
    import resend                       # lazy: only needed if you use Resend
    resend.api_key = settings.RESEND_API_KEY
    resend.Emails.send({
        "from":     f"{settings.TUTOR_NAME} <{settings.RESEND_FROM_EMAIL}>",
        "to":       [f"{to_name} <{to_email}>" if to_name else to_email],
        "subject":  subject,
        "text":     plain,
        "html":     html,
        "reply_to": settings.TUTOR_EMAIL or settings.RESEND_FROM_EMAIL,
    })


def _deliver(to_email, to_name, subject, plain, html) -> None:
    provider = settings.EMAIL_PROVIDER
    if provider == "gmail":
        _send_via_gmail(to_email, to_name, subject, plain, html)
    elif provider == "resend":
        _send_via_resend(to_email, to_name, subject, plain, html)
    else:
        raise RuntimeError(f"Unknown EMAIL_PROVIDER '{provider}' (use 'gmail' or 'resend')")


# ── Outbox ────────────────────────────────────────────────────────────────────

def _enqueue(to_email, to_name, subject, plain, html) -> EmailOutbox:
    row = EmailOutbox(
        to_email=to_email.strip(), to_name=to_name or None,
        subject=subject, text_body=plain, html_body=html,
    )
    db.session.add(row)
    db.session.commit()
    return row


def _attempt(row: EmailOutbox) -> bool:
    """Try to deliver one outbox row and record the outcome."""
    now = datetime.now(timezone.utc)
    row.attempts = (row.attempts or 0) + 1
    try:
        _deliver(row.to_email, row.to_name, row.subject, row.text_body, row.html_body or row.text_body)
        row.status, row.sent_at, row.last_error = "sent", now, None
        ok = True
        logger.info("Email sent to %s (outbox %s)", row.to_email, row.id)
    except Exception as exc:
        ok = False
        row.last_error = str(exc)[:500]
        if row.attempts >= MAX_ATTEMPTS:
            row.status = "failed"
            logger.error("Email to %s permanently failed: %s", row.to_email, exc)
        else:
            delay = BACKOFF_MINUTES[min(row.attempts - 1, len(BACKOFF_MINUTES) - 1)]
            row.next_attempt_at = now + timedelta(minutes=delay)
            logger.warning("Email to %s failed (attempt %d), retry in %d min: %s",
                           row.to_email, row.attempts, delay, exc)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not update outbox row %s", row.id)
    return ok


def flush_outbox(limit: int = 50) -> dict:
    """Retry due pending emails. Needs an app context."""
    now  = datetime.now(timezone.utc)
    rows = (
        EmailOutbox.query
        .filter(EmailOutbox.status == "pending", EmailOutbox.next_attempt_at <= now)
        .order_by(EmailOutbox.created_at)
        .limit(limit)
        .all()
    )
    sent = sum(1 for r in rows if _attempt(r))
    return {"tried": len(rows), "sent": sent, "still_pending": len(rows) - sent}


def start_outbox_worker(app, interval_seconds: int = 60) -> None:
    """Background retry loop. Call once from your app factory (single process only)."""
    # Flask's debug reloader runs the app twice; only start in the real child.
    if app.debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return

    def loop():
        while True:
            time.sleep(interval_seconds)
            with app.app_context():
                try:
                    flush_outbox()
                except Exception:
                    db.session.rollback()
                    logger.exception("Outbox worker error")

    threading.Thread(target=loop, daemon=True, name="email-outbox").start()
    logger.info("Email outbox worker started (every %ds)", interval_seconds)


# ── Generic text → branded HTML ───────────────────────────────────────────────

def _text_to_html(text: str, button_url: Optional[str] = None, button_label: str = "Open") -> str:
    body = _html.escape(text)
    body = re.sub(r'(https?://[^\s<]+)', r'<a href="\1" style="color:#C9973A;">\1</a>', body)
    body = body.replace("\n", "<br>")
    button = (
        f'<p style="text-align:center;margin:24px 0;"><a href="{_html.escape(button_url)}" '
        f'style="background:#0D1B2A;color:#fff;text-decoration:none;padding:14px 32px;'
        f'border-radius:10px;font-weight:600;display:inline-block;">{_html.escape(button_label)}</a></p>'
        if button_url else ""
    )
    return f"""<!DOCTYPE html><html><body style="margin:0;padding:24px 12px;background:#F5F0E8;font-family:Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
<table width="600" style="max-width:600px;width:100%;background:#fff;border-radius:16px;overflow:hidden;">
<tr><td style="background:#0D1B2A;padding:22px;text-align:center;color:#fff;font-size:22px;font-weight:700;">
Lingua<span style="color:#C9973A;">.</span></td></tr>
<tr><td style="padding:28px 32px;color:#374151;font-size:15px;line-height:1.6;">{body}{button}</td></tr>
<tr><td style="background:#F5F0E8;padding:14px;text-align:center;font-size:12px;color:#9CA3AF;">
Sent by {_html.escape(settings.TUTOR_NAME)} via Lingua</td></tr>
</table></td></tr></table></body></html>"""


# ── Public API ────────────────────────────────────────────────────────────────

def send_email(
    to: str,
    subject: str,
    text_body: str,
    html_body: Optional[str] = None,
    context_data: Optional[dict] = None,
    to_name: Optional[str] = None,
) -> bool:
    """
    Queue an email in PostgreSQL and try to send it immediately.
    Returns True if delivered now; False means it is queued for retry
    (the caller should NOT treat that as lost).
    """
    ctx = context_data or {}
    if html_body is None:
        if ctx.get("reset_url"):
            html_body = _text_to_html(text_body, ctx["reset_url"], "Reset Password")
        elif ctx.get("meet_link") and str(ctx["meet_link"]).startswith("http"):
            html_body = _text_to_html(text_body, ctx["meet_link"], "Join Session")
        else:
            html_body = _text_to_html(text_body)

    row = _enqueue(to, to_name or ctx.get("student_name"), subject, text_body, html_body)
    return _attempt(row)


def send_booking_confirmation(
    student_email: str,
    student_name: str,
    language: str,
    meet_link: Optional[str],
    booking_start: Optional[datetime],
    graded_result: Optional[GradedResult] = None,
) -> bool:
    """Booking confirmation with quiz results. Used by /submit-quiz."""
    subject = f"✅ Your {language} lesson is confirmed" + (
        f" — Level {graded_result.cefr_level}" if graded_result else ""
    )
    plain, html = _build_email_content(
        student_name=student_name, language=language, meet_link=meet_link,
        booking_start=booking_start, graded_result=graded_result,
        tutor_name=settings.TUTOR_NAME,
    )
    row = _enqueue(student_email, student_name, subject, plain, html)
    return _attempt(row)


# ── CLI: python -m services.email_service --flush | --status | --test you@x.com
if __name__ == "__main__":
    import argparse
    from flask import Flask

    p = argparse.ArgumentParser()
    p.add_argument("--flush",  action="store_true", help="retry due pending emails")
    p.add_argument("--status", action="store_true", help="show outbox counts")
    p.add_argument("--test",   metavar="EMAIL",     help="send a test email")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO)
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = settings.DATABASE_URL
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)

    with app.app_context():
        db.create_all()          # creates email_outbox if missing
        if args.test:
            ok = send_email(args.test, "Lingua test email", "If you can read this, email works.")
            print("sent" if ok else "queued for retry — see last_error in email_outbox")
        if args.flush:
            print(flush_outbox())
        if args.status:
            for s in ("pending", "sent", "failed"):
                print(s, EmailOutbox.query.filter_by(status=s).count())