"""Unit tests for the auth layer's pure logic.

Deliberately no database or Redis: these cover the decisions that decide whether
a request is allowed through, which is exactly the code where a silent
regression is most expensive. Session storage and the endpoints themselves are
exercised by the end-to-end checks in docs/DEPLOY.md.
"""
from __future__ import annotations

import pytest

from app import auth
from app.agents import tools


# --- password hashing ---------------------------------------------------

def test_password_round_trips():
    stored = auth.hash_password("dovoljno-duga-lozinka")
    assert auth.verify_password(stored, "dovoljno-duga-lozinka")


def test_wrong_password_rejected():
    stored = auth.hash_password("dovoljno-duga-lozinka")
    assert not auth.verify_password(stored, "kriva-lozinka")


def test_hash_is_salted():
    assert auth.hash_password("ista-lozinka") != auth.hash_password("ista-lozinka")


def test_unknown_account_still_verifies_against_dummy():
    # Guards the timing-equalizing branch: a None hash must not raise, because
    # login() calls this for addresses that don't exist.
    assert auth.verify_password(None, "bilo-sto") is False


# --- path classification ------------------------------------------------

@pytest.mark.parametrize("path", ["/login.html", "/register.html", "/privacy.html",
                                  "/style.css", "/auth.css", "/cosmos.js", "/korado-mark.svg", "/portret.json",
                                  "/health", "/auth/login"])
def test_public_paths(path):
    assert auth._classify(path) == "public"


@pytest.mark.parametrize("path", ["/admin.html", "/analytics.html", "/ingest.html",
                                  "/admin/analytics", "/admin/users", "/agents/debug",
                                  "/reindex", "/metrics", "/audio/list"])
def test_admin_paths(path):
    assert auth._classify(path) == "admin"


@pytest.mark.parametrize("path", ["/chat.html", "/app.js", "/ask", "/ask/stream",
                                  "/tts", "/feedback", "/conversations", "/kg/entities/search"])
def test_user_paths(path):
    assert auth._classify(path) == "user"


def test_chat_page_is_not_public():
    # The whole point of the middleware: StaticFiles at "/" would otherwise
    # serve every page to anyone.
    assert auth._classify("/chat.html") != "public"


# --- email validation ---------------------------------------------------

@pytest.mark.parametrize("email", ["a@b.hr", "mirko.test+tag@example.com"])
def test_valid_emails_accepted(email):
    assert auth.RegisterRequest(email=email, password="x" * 12, consent=True).email == email


@pytest.mark.parametrize("email", ["not-an-email", "@example.com", "a@b", "a b@c.hr"])
def test_invalid_emails_rejected(email):
    with pytest.raises(ValueError):
        auth.RegisterRequest(email=email, password="x" * 12, consent=True)


def test_short_password_rejected():
    with pytest.raises(ValueError):
        auth.RegisterRequest(email="a@b.hr", password="kratka", consent=True)


def test_registration_requires_consent():
    with pytest.raises(ValueError):
        auth.RegisterRequest(email="a@b.hr", password="x" * 12, consent=False)


# --- SQL agent guard ----------------------------------------------------

def test_stacked_statement_rejected():
    # The old guard checked only the first token, so this DELETE ran.
    result = tools.query_database("SELECT 1; DELETE FROM feedback")
    assert "error" in result


def test_comment_hidden_statement_rejected():
    result = tools.query_database("SELECT 1 /* x */; DROP TABLE users")
    assert "error" in result


def test_non_select_rejected():
    assert "error" in tools.query_database("UPDATE users SET role='admin'")


def test_comment_only_prefix_does_not_smuggle_update():
    assert "error" in tools.query_database("-- SELECT\nUPDATE users SET role='admin'")
