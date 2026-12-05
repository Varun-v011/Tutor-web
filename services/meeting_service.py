"""Meeting links and Jitsi JWTs. No third-party calls."""
import hashlib
import hmac
import time

import jwt

from config.settings import settings


def room_name(booking) -> str:
    # Group slots share one room; quiz-flow bookings get their own.
    return f"lingua-{booking.slot_id or booking.id}".lower()


def join_key(booking_id: str) -> str:
    """Per-booking secret in the emailed link, so students need no login."""
    digest = hmac.new(settings.JWT_SECRET_KEY.encode(), booking_id.encode(), hashlib.sha256)
    return digest.hexdigest()[:24]


def check_key(booking_id: str, key: str) -> bool:
    return hmac.compare_digest(join_key(booking_id), key or "")


def join_link(booking) -> str:
    return f"{settings.FRONTEND_URL}/meeting/{booking.id}?k={join_key(booking.id)}"


def make_token(room: str, name: str, email: str, moderator: bool, minutes: int = 180) -> str:
    if not settings.JITSI_APP_SECRET:
        raise RuntimeError("JITSI_APP_SECRET is not set")
    now = int(time.time())
    return jwt.encode(
        {
            "aud": "jitsi",
            "iss": settings.JITSI_APP_ID,
            "sub": settings.JITSI_XMPP_DOMAIN,   # "meet.jitsi" for the Docker setup
            "room": room,
            "nbf": now - 60,
            "exp": now + minutes * 60,
            "context": {"user": {"name": name, "email": email or "", "moderator": moderator}},
        },
        settings.JITSI_APP_SECRET,
        algorithm="HS256",
    )