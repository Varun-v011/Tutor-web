"""
manage_users.py — account tools that work without the website.

    python manage_users.py create-admin     create an admin (or promote/reset an existing user)
    python manage_users.py set-password     reset any user's password
    python manage_users.py list             show all users and their roles

Run from the backend folder with the venv active and PostgreSQL running.
Replaces the old reset_admin.py (which wrote to the legacy admin_users table).
"""
import argparse
import getpass
import sys

from flask import Flask

from config.settings import settings
from extensions import db
from models.tables import User
from services.account_service import check_password_rules, hash_password, normalize_email


def _app() -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = settings.DATABASE_URL
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)
    return app


def _ask_password() -> str:
    pw1 = getpass.getpass("New password (min 8 characters): ")
    pw2 = getpass.getpass("Repeat password: ")
    if pw1 != pw2:
        sys.exit("Passwords don't match.")
    try:
        check_password_rules(pw1)
    except ValueError as exc:
        sys.exit(str(exc))
    return pw1


def create_admin() -> None:
    try:
        email = normalize_email(input("Admin email: "))
    except ValueError as exc:
        sys.exit(str(exc))

    user = User.query.filter_by(email=email).first()
    if user and user.role != "admin":
        answer = input(f"{email} already exists as a {user.role}. Make this account an admin? [y/N] ")
        if answer.strip().lower() != "y":
            sys.exit("Cancelled.")
    if not user:
        name = input("Name [Admin]: ").strip() or "Admin"
        user = User(email=email, name=name, role="admin")
        db.session.add(user)

    user.role = "admin"
    user.is_active = True
    user.password_hash = hash_password(_ask_password())
    db.session.commit()
    print(f"Done. {email} is an admin.")


def set_password() -> None:
    try:
        email = normalize_email(input("User email: "))
    except ValueError as exc:
        sys.exit(str(exc))
    user = User.query.filter_by(email=email).first()
    if not user:
        sys.exit("No user with that email.")
    user.password_hash = hash_password(_ask_password())
    db.session.commit()
    print(f"Password updated for {email} ({user.role}).")


def list_users() -> None:
    rows = User.query.order_by(User.role, User.email).all()
    print(f"{'role':<9} {'active':<7} {'password':<9} email")
    for u in rows:
        print(f"{u.role:<9} {str(u.is_active):<7} {'set' if u.password_hash else 'NOT SET':<9} {u.email}")
    print(f"\n{len(rows)} users")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Lingua account tools")
    parser.add_argument("command", choices=["create-admin", "set-password", "list"])
    args = parser.parse_args()

    with _app().app_context():
        {"create-admin": create_admin, "set-password": set_password, "list": list_users}[args.command]()