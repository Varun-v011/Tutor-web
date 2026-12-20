"""
smoke_test.py — runs the whole multi-role flow against your RUNNING server.

    python smoke_test.py --admin-email you@example.com
    python smoke_test.py --admin-email you@example.com --mail-base yourname@gmail.com

What it does: admin invites a tutor -> tutor sets a password -> admin activates and verifies ->
tutor publishes a slot -> a new student registers, finds the tutor and slot, books it ->
dashboards show it -> classroom join rules -> cancel frees the seat -> permission checks.

--mail-base sends test emails to your own inbox using Gmail "+" addresses
(you+tutor123@gmail.com) instead of example.com addresses that would bounce.

It leaves test users (tutor / student) in the database. Their emails are printed at the end.
Needs: MEETING_PROVIDER=jitsi and JITSI_APP_SECRET set (for the classroom join checks).
"""
import argparse
import getpass
import secrets
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import requests

parser = argparse.ArgumentParser()
parser.add_argument("--base", default="http://localhost:5000")
parser.add_argument("--admin-email", required=True)
parser.add_argument("--mail-base", default="", help="your real address, e.g. me@gmail.com")
args = parser.parse_args()

BASE = args.base.rstrip("/")
PASSWORD = "Test-pass-" + secrets.token_hex(4)
tag = secrets.token_hex(3)

if args.mail_base and "@" in args.mail_base:
    local, domain = args.mail_base.split("@", 1)
    tutor_email, student_email = f"{local}+tutor{tag}@{domain}", f"{local}+student{tag}@{domain}"
else:
    tutor_email, student_email = f"tutor-{tag}@example.com", f"student-{tag}@example.com"

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {extra}")


def call(method, path, token=None, **kw):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = requests.request(method, BASE + path, headers=headers, timeout=30, **kw)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def section(title):
    print(f"\n{title}")


# ── 1. admin ────────────────────────────────────────────────────────────────
section("1. Admin login")
admin_pw = getpass.getpass(f"Password for {args.admin_email}: ")
code, body = call("POST", "/auth/login", json={"email": args.admin_email, "password": admin_pw})
check("admin can log in", code == 200 and body.get("user", {}).get("role") == "admin", f"(got {code} {body})")
if code != 200:
    sys.exit("Cannot continue without an admin login.")
admin = body["access_token"]

# ── 2. invite a tutor ───────────────────────────────────────────────────────
section("2. Tutor invite")
code, body = call("POST", "/admin/tutors", admin, json={
    "name": "Smoke Tutor", "email": tutor_email, "headline": "Test tutor",
    "languages": [{"language": "English", "proficiency": "native", "levels": ["beginner", "intermediate"]}],
})
check("admin invites a tutor", code == 201, f"(got {code} {body})")
tutor_id = body.get("tutor", {}).get("id")
invite_token = parse_qs(urlparse(body.get("invite_url", "")).query).get("token", [""])[0]
check("invite link carries a token", bool(invite_token))

code, _ = call("POST", "/auth/login", json={"email": tutor_email, "password": PASSWORD})
check("tutor cannot log in before setting a password", code == 401)

code, body = call("POST", "/auth/reset-password", json={"token": invite_token, "password": PASSWORD, "accept_conduct": True})
check("tutor sets a password from the invite", code == 200 and body.get("user", {}).get("role") == "tutor", f"(got {code} {body})")
tutor = body.get("access_token")

code, body = call("POST", "/auth/reset-password", json={"token": invite_token, "password": PASSWORD})
check("invite link cannot be used twice", code == 400)

code, _ = call("POST", "/tutor/slots", tutor, json={})
check("invited (not yet active) tutor cannot publish slots", code == 403)

code, body = call("PATCH", f"/admin/tutors/{tutor_id}", admin, json={"status": "active", "verified": True,
                                                                     "verification_note": "smoke test"})
check("admin activates and verifies the tutor", code == 200 and body.get("tutor", {}).get("verified") is True, f"(got {code} {body})")

# ── 3. tutor publishes a slot ───────────────────────────────────────────────
section("3. Tutor availability")
start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
end = start + timedelta(minutes=30)
code, body = call("POST", "/tutor/slots", tutor, json={"slot_start": start.isoformat(), "slot_end": end.isoformat(),
                                                       "language": "English"})
check("tutor creates a slot", code == 201, f"(got {code} {body})")
slot_id = body.get("slot", {}).get("id")

code, _ = call("POST", "/tutor/slots", tutor, json={"slot_start": (start + timedelta(minutes=10)).isoformat(),
                                                     "slot_end": (end + timedelta(minutes=10)).isoformat(),
                                                     "language": "English"})
check("overlapping slot is refused", code == 409)

code, _ = call("POST", "/tutor/slots", tutor, json={"slot_start": (start + timedelta(hours=2)).isoformat(),
                                                     "slot_end": (end + timedelta(hours=2)).isoformat(),
                                                     "language": "German"})
check("slot in a language the tutor doesn't teach is refused", code == 400)

# ── 4. student ──────────────────────────────────────────────────────────────
section("4. Student sign-up and discovery")
code, body = call("POST", "/auth/register", json={"name": "Smoke Student", "email": student_email,
                                                   "password": PASSWORD, "role": "admin"})
check("student registers", code == 201, f"(got {code} {body})")
check("role field in sign-up is ignored", body.get("user", {}).get("role") == "student")
student = body.get("access_token")

code, body = call("GET", "/tutors?language=English&difficulty=beginner")
check("tutor appears in the public list", code == 200 and any(t["id"] == tutor_id for t in body), f"(got {code})")
check("public list hides email and private note",
      all("email" not in t and "verification_note" not in t for t in body))

code, body = call("GET", "/tutors?language=German")
check("tutor is not listed for a language they don't teach", all(t["id"] != tutor_id for t in body))

code, body = call("GET", "/slots?language=English&difficulty=beginner")
mine = [s for s in body if s["id"] == slot_id] if code == 200 else []
check("slot is listed", len(mine) == 1)
check("public slots expose no meeting link", mine and "meet_link" not in mine[0] and "html_link" not in mine[0])

# ── 5. booking ──────────────────────────────────────────────────────────────
section("5. Booking")
code, _ = call("POST", f"/slots/{slot_id}/book")
check("booking without login is refused", code == 401)

code, body = call("POST", f"/slots/{slot_id}/book", student)
check("student books the slot", code == 201, f"(got {code} {body})")
booking_id = body.get("booking_id")

code, _ = call("POST", f"/slots/{slot_id}/book", student)
check("second booking is refused while one is upcoming", code == 409)

code, body = call("GET", "/student/dashboard", student)
check("student dashboard shows the next session",
      code == 200 and (body.get("next_session") or {}).get("id") == booking_id, f"(got {code})")

code, body = call("GET", "/tutor/bookings?scope=upcoming", tutor)
check("tutor sees the booking with the student", code == 200 and any(b["id"] == booking_id for b in body))

code, body = call("GET", "/tutor/students", tutor)
check("tutor student list includes the student", code == 200 and len(body) == 1)

# ── 6. classroom rules ──────────────────────────────────────────────────────
section("6. Classroom join rules")
code, body = call("GET", f"/meeting/{booking_id}/join", student)
check("student is told it is too early (slot is tomorrow)", code == 403 and "opens_at" in body, f"(got {code} {body})")

code, body = call("GET", f"/meeting/{booking_id}/join", tutor)
check("the booked tutor can join as moderator", code == 200 and body.get("moderator") is True,
      f"(got {code} {body}; is JITSI_APP_SECRET set?)")

code, _ = call("GET", f"/meeting/{booking_id}/join")
check("anonymous join without the key is refused", code == 403)

# ── 7. permissions ──────────────────────────────────────────────────────────
section("7. Permissions")
code, _ = call("GET", "/tutor/bookings", student)
check("student cannot use tutor endpoints", code == 403)
code, _ = call("GET", "/admin/tutors", tutor)
check("tutor cannot use admin endpoints", code == 403)
code, _ = call("GET", "/student/dashboard")
check("no token gives 401", code == 401)
code, body = call("GET", "/auth/me", student)
check("/auth/me returns the student", code == 200 and body["user"]["role"] == "student")

# ── 8. cancel ───────────────────────────────────────────────────────────────
section("8. Cancel")
code, body = call("POST", f"/student/bookings/{booking_id}/cancel", student)
check("student cancels (more than 2 hours ahead)", code == 200, f"(got {code} {body})")
code, body = call("GET", "/slots?language=English", )
check("cancelled seat is bookable again", any(s["id"] == slot_id for s in body))

# ── cleanup ─────────────────────────────────────────────────────────────────
call("DELETE", f"/tutor/slots/{slot_id}", tutor)
call("PATCH", f"/admin/tutors/{tutor_id}", admin, json={"status": "deactivated"})

print(f"\n{passed} passed, {failed} failed")
print(f"Test accounts left in the database: {tutor_email} (deactivated tutor), {student_email} (student)")
sys.exit(1 if failed else 0)