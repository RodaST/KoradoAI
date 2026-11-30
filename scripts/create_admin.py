"""Create or promote the first administrator account.

There is no way to bootstrap an admin through the UI — the admin pages are
themselves admin-gated — so the first one is made here:

    docker compose exec web python -m scripts.create_admin mirko@example.com

Prompts for the password (twice, hidden). Re-running for an existing address
promotes that account to admin and approves it instead of failing, which is the
recovery path if you lock yourself out.
"""
from __future__ import annotations

import getpass
import sys

from app.auth import MIN_PASSWORD_LENGTH, create_user, get_user_by_email, hash_password
from app.database import get_db_cursor


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: python -m scripts.create_admin <email>", file=sys.stderr)
        return 2

    email = sys.argv[1].strip()
    existing = get_user_by_email(email)

    if existing:
        print(f"Account {email} already exists — promoting to approved admin.")
        with get_db_cursor() as cur:
            cur.execute(
                "UPDATE users SET role='admin', status='approved', approved_at=NOW() WHERE id=%s",
                (existing["id"],),
            )
        if input("Also set a new password? [y/N] ").strip().lower() == "y":
            password = _prompt_password()
            if password is None:
                return 1
            with get_db_cursor() as cur:
                cur.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                            (hash_password(password), existing["id"]))
        print("Done.")
        return 0

    password = _prompt_password()
    if password is None:
        return 1

    user = create_user(
        email=email,
        password=password,
        display_name=input("Display name (optional): ").strip() or None,
        status="approved",
        role="admin",
        consent=True,
    )
    print(f"Created admin #{user['id']} <{user['email']}>. Log in at /login.html")
    return 0


def _prompt_password() -> str | None:
    password = getpass.getpass("Password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", file=sys.stderr)
        return None
    if password != getpass.getpass("Repeat password: "):
        print("Passwords do not match.", file=sys.stderr)
        return None
    return password


if __name__ == "__main__":
    raise SystemExit(main())
