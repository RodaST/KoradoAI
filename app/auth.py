"""User accounts, sessions, access control and rate limiting.

Sessions are server-side: an opaque random token lives in an httpOnly cookie and
the record lives in Redis. Redis is already a hard dependency (conversation
memory, RQ, answer cache), so this adds no infrastructure — and unlike a JWT it
can be revoked the instant an admin blocks an account, which this app needs
because approval is the cost control on a paid LLM backend.

The session record caches `role` and `status` so the hot path costs one Redis
GET and no database round-trip (the pool only has 10 connections). Changing a
user's role or status therefore has to invalidate their sessions explicitly —
`revoke_user_sessions()`, called from the admin endpoints, does that via the
`auth_user_sessions:{id}` index set.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Literal, Optional

import redis
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHash, VerifyMismatchError
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from .database import get_db_cursor, transaction

logger = logging.getLogger(__name__)

# --- Configuration -----------------------------------------------------------

SESSION_COOKIE = "korado_session"
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_DAYS", "30")) * 86400
MIN_PASSWORD_LENGTH = 10

_redis_client: Optional[redis.Redis] = None
_hasher = PasswordHasher()

# Verifying against this on an unknown email keeps login timing flat, so the
# response time doesn't reveal which addresses are registered.
_DUMMY_HASH = _hasher.hash("timing-equalizer-not-a-real-password")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}$")


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(
            os.getenv("REDIS_URL", "redis://redis:6379/0"), decode_responses=True
        )
    return _redis_client


def cookie_is_secure() -> bool:
    """Secure cookies require HTTPS; local http:// development would break."""
    return os.getenv("COOKIE_SECURE", "false").lower() == "true"


# --- Rate limiting -----------------------------------------------------------


def check_rate(bucket: str, identity: str, limit: int, window_seconds: int) -> bool:
    """Fixed-window counter. True when the call is allowed.

    Fails open: if Redis is unreachable the app keeps serving rather than
    locking everyone out. The cost ceiling is then whatever the LLM provider's
    own spend limit is, which is why that must also be set.
    """
    if limit <= 0:
        return False
    key = f"ratelimit:{bucket}:{identity}"
    try:
        r = get_redis()
        count = r.incr(key)
        if count == 1:
            r.expire(key, window_seconds)
        return count <= limit
    except redis.RedisError as e:
        logger.error("Rate limit check failed (allowing request): %s", e)
        return True


def rate_usage(bucket: str, identity: str) -> int:
    try:
        return int(get_redis().get(f"ratelimit:{bucket}:{identity}") or 0)
    except (redis.RedisError, ValueError):
        return 0


def client_ip(request: Request) -> str:
    """Client address, trusting X-Forwarded-For only from the tunnel in front.

    Tailscale Funnel / Cloudflare terminate TLS and append the real address, so
    the left-most entry is the caller. Without a proxy this header is
    attacker-controlled, hence the explicit opt-in.
    """
    if os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true":
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# --- Password hashing --------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: Optional[str], password: str) -> bool:
    try:
        _hasher.verify(stored_hash or _DUMMY_HASH, password)
        return True
    except (VerifyMismatchError, InvalidHash):
        return False
    except Exception as e:  # argon2 raises a few other subclasses on bad input
        logger.warning("Password verification error: %s", e)
        return False


# --- Session store -----------------------------------------------------------


def _session_key(token: str) -> str:
    # Store the hash, not the token: a Redis dump then contains no usable
    # credential.
    return f"auth_session:{hashlib.sha256(token.encode()).hexdigest()}"


def create_session(user: dict) -> str:
    token = secrets.token_urlsafe(32)
    record = {
        "user_id": user["id"],
        "email": user["email"],
        "role": user["role"],
        "status": user["status"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    r = get_redis()
    key = _session_key(token)
    pipe = r.pipeline()
    pipe.setex(key, SESSION_TTL_SECONDS, json.dumps(record))
    pipe.sadd(f"auth_user_sessions:{user['id']}", key)
    pipe.expire(f"auth_user_sessions:{user['id']}", SESSION_TTL_SECONDS)
    pipe.execute()
    return token


def read_session(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    try:
        r = get_redis()
        key = _session_key(token)
        raw = r.get(key)
        if not raw:
            return None
        r.expire(key, SESSION_TTL_SECONDS)  # sliding window
        return json.loads(raw)
    except (redis.RedisError, json.JSONDecodeError) as e:
        logger.error("Session read failed: %s", e)
        return None


def destroy_session(token: Optional[str]) -> None:
    if not token:
        return
    try:
        r = get_redis()
        key = _session_key(token)
        raw = r.get(key)
        if raw:
            try:
                r.srem(f"auth_user_sessions:{json.loads(raw)['user_id']}", key)
            except (json.JSONDecodeError, KeyError):
                pass
        r.delete(key)
    except redis.RedisError as e:
        logger.error("Session destroy failed: %s", e)


def revoke_user_sessions(user_id: int) -> None:
    """Log a user out everywhere — used when blocking or changing their role."""
    try:
        r = get_redis()
        index = f"auth_user_sessions:{user_id}"
        keys = r.smembers(index)
        if keys:
            r.delete(*keys)
        r.delete(index)
    except redis.RedisError as e:
        logger.error("Session revocation failed for user %s: %s", user_id, e)


# --- User data access --------------------------------------------------------

_USER_FIELDS = (
    "id, email, display_name, role, status, created_at, last_login_at, consent_at"
)


def get_user_by_email(email: str, cur=None) -> Optional[dict]:
    sql = f"SELECT {_USER_FIELDS}, password_hash FROM users WHERE LOWER(email) = LOWER(%s)"
    if cur is not None:
        cur.execute(sql, (email,))
        row = cur.fetchone()
    else:
        with get_db_cursor() as c:
            c.execute(sql, (email,))
            row = c.fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id: int, cur=None) -> Optional[dict]:
    sql = f"SELECT {_USER_FIELDS} FROM users WHERE id = %s"
    if cur is not None:
        cur.execute(sql, (user_id,))
        row = cur.fetchone()
    else:
        with get_db_cursor() as c:
            c.execute(sql, (user_id,))
            row = c.fetchone()
    return dict(row) if row else None


def create_user(
    email: str,
    password: str,
    display_name: Optional[str],
    status: str,
    role: str = "user",
    invite_code: Optional[str] = None,
    consent: bool = True,
    cur=None,
) -> dict:
    """Insert a user. Pass `cur` to join an enclosing transaction — registration
    with an invite code needs the code's consumption and this insert to commit or
    fail together, or a failed signup burns the invite."""
    def _insert(c):
        c.execute(
            f"""
            INSERT INTO users (email, password_hash, display_name, role, status,
                               invite_code_used, consent_at, approved_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING {_USER_FIELDS}
            """,
            (
                email.strip(),
                hash_password(password),
                (display_name or "").strip() or None,
                role,
                status,
                invite_code,
                datetime.now(timezone.utc) if consent else None,
                datetime.now(timezone.utc) if status == "approved" else None,
            ),
        )
        return dict(c.fetchone())

    if cur is not None:
        return _insert(cur)
    with transaction() as c:
        return _insert(c)


def claim_invite_code(code: str, cur) -> bool:
    """Atomically consume one use of an invite code. Must run inside a transaction."""
    cur.execute(
        """
        UPDATE invite_codes
           SET used_count = used_count + 1
         WHERE code = %s
           AND used_count < max_uses
           AND (expires_at IS NULL OR expires_at > NOW())
        RETURNING code
        """,
        (code,),
    )
    return cur.fetchone() is not None


# --- Request models ----------------------------------------------------------


class RegisterRequest(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=200)
    display_name: Optional[str] = Field(default=None, max_length=100)
    invite_code: Optional[str] = Field(default=None, max_length=64)
    consent: bool

    @field_validator("email")
    @classmethod
    def _valid_email(cls, v: str) -> str:
        v = v.strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("Neispravna email adresa")
        return v

    @field_validator("consent")
    @classmethod
    def _must_consent(cls, v: bool) -> bool:
        if not v:
            raise ValueError("Privola je obavezna")
        return v


class LoginRequest(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(max_length=200)


class UserPatchRequest(BaseModel):
    status: Optional[Literal["pending", "approved", "blocked"]] = None
    role: Optional[Literal["user", "admin"]] = None


class InviteRequest(BaseModel):
    max_uses: int = Field(default=1, ge=1, le=100)
    note: Optional[str] = Field(default=None, max_length=200)
    expires_days: Optional[int] = Field(default=None, ge=1, le=365)


# --- Dependencies ------------------------------------------------------------


def get_current_user(request: Request) -> Optional[dict]:
    """Session record for this request, or None. Never raises."""
    cached = getattr(request.state, "auth_user", None)
    if cached is not None:
        return cached
    session = read_session(request.cookies.get(SESSION_COOKIE))
    request.state.auth_user = session
    return session


def require_user(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Prijava je obavezna")
    return user


def require_approved_user(request: Request) -> dict:
    user = require_user(request)
    if user.get("status") == "blocked":
        raise HTTPException(status_code=403, detail="Račun je blokiran")
    if user.get("status") != "approved":
        raise HTTPException(
            status_code=403,
            detail="Račun čeka odobrenje administratora",
        )
    return user


def require_admin(request: Request, x_admin_token: str | None = Header(None)) -> Optional[dict]:
    """Admin access via session cookie, or the X-Admin-Token header for CLI use.

    Replaces the old ALLOW_OPEN_ADMIN escape hatch, which defaulted the whole
    admin surface — ingestion, persona edits, the SQL agent — to unauthenticated.
    """
    user = get_current_user(request)
    if user and user.get("role") == "admin" and user.get("status") == "approved":
        return user

    token = os.getenv("ADMIN_TOKEN")
    if token and x_admin_token and secrets.compare_digest(x_admin_token, token):
        return None

    raise HTTPException(status_code=403 if user else 401, detail="Nemate ovlasti")


# --- Router ------------------------------------------------------------------

router = APIRouter(prefix="/auth", tags=["auth"])


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=cookie_is_secure(),
        samesite="lax",
        path="/",
    )


def _public_user(user: dict) -> dict:
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user.get("display_name"),
        "role": user["role"],
        "status": user["status"],
    }


@router.post("/register")
def register(payload: RegisterRequest, request: Request, response: Response):
    ip = client_ip(request)
    if not check_rate("register", ip, limit=3, window_seconds=3600):
        raise HTTPException(429, "Previše pokušaja registracije. Pokušajte kasnije.")

    if get_user_by_email(payload.email):
        # Same response as success would be nicer for privacy, but an account
        # that silently doesn't exist is worse UX than admitting the collision.
        raise HTTPException(409, "Račun s tom adresom već postoji")

    if payload.invite_code:
        code = payload.invite_code.strip()
        # One transaction: claiming the code and creating the account either both
        # land or neither does.
        with transaction() as cur:
            if not claim_invite_code(code, cur):
                raise HTTPException(400, "Pozivnica nije važeća ili je iskorištena")
            status = "approved"
            user = create_user(
                payload.email,
                payload.password,
                payload.display_name,
                status=status,
                invite_code=code,
                consent=payload.consent,
                cur=cur,
            )
    else:
        status = "pending"
        user = create_user(
            payload.email,
            payload.password,
            payload.display_name,
            status=status,
            consent=payload.consent,
        )

    if status == "approved":
        _set_session_cookie(response, create_session(user))

    return {
        "user": _public_user(user),
        "message": (
            "Račun je aktiviran." if status == "approved"
            else "Račun je kreiran i čeka odobrenje administratora."
        ),
    }


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response):
    ip = client_ip(request)
    if not check_rate("login", ip, limit=5, window_seconds=900):
        raise HTTPException(429, "Previše pokušaja prijave. Pokušajte za 15 minuta.")

    user = get_user_by_email(payload.email)
    # Runs even when the account is unknown so both paths cost the same time.
    password_ok = verify_password(user.get("password_hash") if user else None,
                                 payload.password)
    if not user or not password_ok:
        raise HTTPException(401, "Neispravna email adresa ili lozinka")

    if user["status"] == "blocked":
        raise HTTPException(403, "Račun je blokiran")

    with get_db_cursor() as cur:
        cur.execute("UPDATE users SET last_login_at = NOW() WHERE id = %s", (user["id"],))

    _set_session_cookie(response, create_session(user))
    return {"user": _public_user(user)}


@router.post("/logout")
def logout(request: Request, response: Response):
    destroy_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    session = get_current_user(request)
    if not session:
        raise HTTPException(401, "Niste prijavljeni")

    user = get_user_by_id(session["user_id"])
    if not user:
        destroy_session(request.cookies.get(SESSION_COOKIE))
        raise HTTPException(401, "Račun više ne postoji")

    ask_limit = int(os.getenv("ASK_DAILY_LIMIT", "30"))
    return {
        **_public_user(user),
        "ask_used_today": rate_usage("ask_daily", str(user["id"])),
        "ask_limit": ask_limit,
    }


@router.delete("/me")
def delete_me(request: Request, user=Depends(require_user)):
    """GDPR erasure. Ratings survive anonymized — they carry no personal data
    once detached, and deleting them would silently degrade answer quality."""
    user_id = user["user_id"]
    with transaction() as cur:
        cur.execute("UPDATE feedback SET user_id = NULL WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM query_traces WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM conversations WHERE user_id = %s", (user_id,))  # messages CASCADE
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
    revoke_user_sessions(user_id)
    return {"deleted": True}


# --- Admin: user management --------------------------------------------------

admin_router = APIRouter(prefix="/admin", tags=["admin-users"])


@admin_router.get("/users")
def list_users(status_filter: Optional[str] = None, _admin=Depends(require_admin)):
    sql = f"SELECT {_USER_FIELDS} FROM users"
    params: tuple = ()
    if status_filter in ("pending", "approved", "blocked"):
        sql += " WHERE status = %s"
        params = (status_filter,)
    sql += " ORDER BY created_at DESC LIMIT 500"

    with get_db_cursor() as cur:
        cur.execute(sql, params)
        users = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) AS n FROM users WHERE status = 'pending'")
        pending = cur.fetchone()["n"]
    return {"users": users, "pending_count": pending}


@admin_router.patch("/users/{user_id}")
def patch_user(user_id: int, payload: UserPatchRequest, admin=Depends(require_admin)):
    if payload.status is None and payload.role is None:
        raise HTTPException(400, "Ništa za promijeniti")

    sets, params = [], []
    if payload.status is not None:
        sets.append("status = %s")
        params.append(payload.status)
        if payload.status == "approved":
            sets.append("approved_at = NOW()")
            if admin:
                sets.append("approved_by = %s")
                params.append(admin["user_id"])
    if payload.role is not None:
        sets.append("role = %s")
        params.append(payload.role)

    params.append(user_id)
    with get_db_cursor() as cur:
        cur.execute(
            f"UPDATE users SET {', '.join(sets)} WHERE id = %s RETURNING {_USER_FIELDS}",
            tuple(params),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Korisnik ne postoji")

    # Cached role/status in live sessions is now stale; force a fresh login.
    revoke_user_sessions(user_id)
    return dict(row)


@admin_router.post("/invites")
def create_invite(payload: InviteRequest, admin=Depends(require_admin)):
    code = secrets.token_urlsafe(9)
    with get_db_cursor() as cur:
        cur.execute(
            """
            INSERT INTO invite_codes (code, created_by, max_uses, note, expires_at)
            VALUES (%s, %s, %s, %s,
                    CASE WHEN %s IS NULL THEN NULL ELSE NOW() + (%s || ' days')::interval END)
            RETURNING code, max_uses, used_count, note, expires_at, created_at
            """,
            (
                code,
                admin["user_id"] if admin else None,
                payload.max_uses,
                payload.note,
                payload.expires_days,
                payload.expires_days,
            ),
        )
        return dict(cur.fetchone())


@admin_router.get("/invites")
def list_invites(_admin=Depends(require_admin)):
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT code, max_uses, used_count, note, expires_at, created_at
              FROM invite_codes ORDER BY created_at DESC LIMIT 100
            """
        )
        return {"invites": [dict(r) for r in cur.fetchall()]}


# --- Middleware --------------------------------------------------------------

# StaticFiles mounted at "/" cannot carry route dependencies, so page-level
# access control has to happen before routing. Route deps stay on the API
# endpoints as well — this is the outer gate, not the only one.

_PUBLIC_PATHS = {
    "/login.html",
    "/register.html",
    "/privacy.html",
    "/style.css",
    # Login/register page assets (styling, animation, logo) — no data.
    "/auth.css",
    "/cosmos.js",
    "/korado-mark.svg",
    "/portret.json",
    "/health",
    "/favicon.ico",
}
_PUBLIC_PREFIXES = ("/auth/",)

_ADMIN_PATHS = {"/admin.html", "/ingest.html", "/analytics.html"}
_ADMIN_PREFIXES = ("/admin", "/agents", "/ingest", "/reindex", "/audio", "/metrics")

_STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _origin_allowed(request: Request) -> bool:
    """Reject cross-site state-changing requests (CSRF defence alongside SameSite)."""
    origin = request.headers.get("origin")
    if not origin:
        return True  # non-browser clients (curl, the ingest CLI) send none

    allowed = {o.strip().rstrip("/") for o in os.getenv("PUBLIC_ORIGIN", "").split(",") if o.strip()}
    # Behind a TLS-terminating tunnel the app sees http:// while the browser
    # sends https://, so PUBLIC_ORIGIN is what actually matches in production.
    allowed.add(f"{request.url.scheme}://{request.url.netloc}")

    if origin.rstrip("/") in allowed:
        return True
    logger.warning(
        "Rejected %s %s: Origin %r not in allowed set %s — set PUBLIC_ORIGIN to the public URL",
        request.method, request.url.path, origin, sorted(allowed),
    )
    return False


def _classify(path: str) -> str:
    if path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES):
        return "public"
    if path in _ADMIN_PATHS or path.startswith(_ADMIN_PREFIXES):
        return "admin"
    return "user"


async def auth_middleware(request: Request, call_next):
    from fastapi.responses import JSONResponse, RedirectResponse

    path = request.url.path

    if request.method in _STATE_CHANGING and not _origin_allowed(request):
        return JSONResponse({"detail": "Neispravan izvor zahtjeva"}, status_code=403)

    level = _classify(path)
    if level != "public":
        session = read_session(request.cookies.get(SESSION_COOKIE))
        request.state.auth_user = session

        ok = bool(session)
        if ok and level == "admin":
            ok = session.get("role") == "admin" and session.get("status") == "approved"
        elif ok:
            ok = session.get("status") == "approved"

        if not ok:
            # An admin-token CLI call has no cookie; let the route dependency
            # judge it instead of blocking here.
            if session is None and request.headers.get("x-admin-token"):
                pass
            elif _wants_html(request):
                return RedirectResponse("/login.html", status_code=302)
            elif session is None:
                return JSONResponse({"detail": "Prijava je obavezna"}, status_code=401)
            else:
                detail = (
                    "Račun čeka odobrenje administratora"
                    if session.get("status") == "pending"
                    else "Nemate ovlasti"
                )
                return JSONResponse({"detail": detail}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    # SAMEORIGIN, not DENY: chat.html shows Admin / Content Studio / Analitika in an
    # iframe of the same app. Other sites still cannot frame it (clickjacking).
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    response.headers["Referrer-Policy"] = "same-origin"
    # Pages and their assets: always revalidate (ETag → cheap 304). Without this,
    # phones kept an old chat.css after a deploy.
    if path.endswith((".html", ".css", ".js", ".svg", "/portret.json")) or path == "/":
        response.headers["Cache-Control"] = "no-cache"
    return response
