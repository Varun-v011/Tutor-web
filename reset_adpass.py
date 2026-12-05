import getpass
import uuid

import bcrypt
from sqlalchemy import create_engine, text

from config.settings import settings

email = input("Admin email: ").strip().lower()
pw1 = getpass.getpass("New password (min 8 chars): ")
pw2 = getpass.getpass("Repeat password: ")

if pw1 != pw2:
    raise SystemExit("Passwords don't match.")
if len(pw1) < 8:
    raise SystemExit("Password must be at least 8 characters (the login route requires it).")

hashed = bcrypt.hashpw(pw1.encode(), bcrypt.gensalt()).decode()

engine = create_engine(settings.DATABASE_URL)
with engine.begin() as conn:
    updated = conn.execute(
        text("UPDATE admin_users SET password_hash = :h WHERE email = :e"),
        {"h": hashed, "e": email},
    ).rowcount
    if updated:
        print(f"Password updated for {email}.")
    else:
        conn.execute(
            text("INSERT INTO admin_users (id, email, password_hash) VALUES (:i, :e, :h)"),
            {"i": str(uuid.uuid4()), "e": email, "h": hashed},
        )
        print(f"No admin with that email existed, so {email} was created.")