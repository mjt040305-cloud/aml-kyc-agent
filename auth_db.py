"""
auth_db.py
----------
Individual compliance-officer account management, backed by SQLite.

Passwords are NEVER stored in plaintext - each is hashed with
PBKDF2-HMAC-SHA256 (600,000 iterations, via Python's standard `hashlib` -
no extra dependency) using a unique random salt per officer. Hashes are
stored as "pbkdf2_sha256$<iterations>$<hex>" so the work factor can be
raised again later; legacy hashes (plain hex, 200,000 iterations) still
verify and are transparently upgraded on the next successful login.

There is no code path anywhere in this module, or intended to exist in
app.py, that lets an officer type another officer's name to "become" them.
The ONLY way to attach an authenticated identity to a session is a
successful call to verify_login(). Every compliance decision recorded by
the app must use the officer dict returned from that call - never a
free-text name field.

Controls in this version:
- Failed-attempt lockout on both login and password reset (brute-force
  protection) - see MAX_FAILED_ATTEMPTS / LOCKOUT_SECONDS.
- Senior roles (the only roles allowed to co-sign a High-risk escalation)
  can only be created with an invite code held by the administrator, so
  nobody can self-register into the second-signer role.
- Officer records returned to the app never contain password or
  security-answer hashes/salts.
- Password-reset question lookup does not reveal whether an account exists.
"""

import sqlite3
import hashlib
import secrets
import os
import re
import time
from tz_utils import zim_now_str
from contextlib import contextmanager

# On Streamlit Community Cloud this file lives on the app's local disk,
# which persists across ordinary session/browser restarts but is NOT
# guaranteed to survive a full app redeploy or container recycle on the
# free tier. See case_store.py's module docstring for the same caveat.
DB_PATH = os.environ.get("AML_AGENT_DB_PATH", "aml_agent.db")

PBKDF2_ITERATIONS = 600_000
LEGACY_ITERATIONS = 200_000
HASH_PREFIX = "pbkdf2_sha256$"

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 15 * 60

JUNIOR_ROLE = "Compliance Officer"
SENIOR_ROLES = {"Senior Compliance Officer", "Compliance Manager"}
ALL_ROLES = [JUNIOR_ROLE, "Senior Compliance Officer", "Compliance Manager"]

_OFFICER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,40}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


SECURITY_QUESTIONS = [
    "What was the name of your first school?",
    "What is your mother's maiden name?",
    "What was the make of your first car?",
    "What city were you born in?",
    "What is the name of your favourite childhood teacher?",
]

_SECRET_COLUMNS = ("password_hash", "salt", "security_answer_hash", "security_answer_salt")


def _public(row) -> dict:
    """Officer record with every hash/salt column removed."""
    officer = dict(row)
    for col in _SECRET_COLUMNS:
        officer.pop(col, None)
    return officer


def init_auth_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS officers (
                officer_id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                security_question TEXT,
                security_answer_hash TEXT,
                security_answer_salt TEXT
            )
        """)
        # Backward-compatible migration for accounts registered before the
        # forgot-password feature existed - SQLite has no
        # "ADD COLUMN IF NOT EXISTS", so attempt each and ignore if already present.
        for stmt in [
            "ALTER TABLE officers ADD COLUMN security_question TEXT",
            "ALTER TABLE officers ADD COLUMN security_answer_hash TEXT",
            "ALTER TABLE officers ADD COLUMN security_answer_salt TEXT",
        ]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass
        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                key TEXT PRIMARY KEY,
                fails INTEGER NOT NULL DEFAULT 0,
                locked_until REAL NOT NULL DEFAULT 0
            )
        """)


# ---------------------------------------------------------------------------
# Hashing helpers
# ---------------------------------------------------------------------------

def _hash_password(password: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()
    return f"{HASH_PREFIX}{iterations}${digest}"


def _check_password(password: str, salt: bytes, stored: str):
    """Returns (matches: bool, iterations_used: int). Understands both the
    current prefixed format and legacy plain-hex (200k-iteration) hashes."""
    if stored.startswith(HASH_PREFIX):
        _, iterations_str, digest = stored.split("$", 2)
        iterations = int(iterations_str)
    else:
        iterations, digest = LEGACY_ITERATIONS, stored
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()
    return secrets.compare_digest(candidate, digest), iterations


# A fixed dummy hash so login for an unknown account costs the same time as
# for a real one (no timing-based account enumeration).
_DUMMY_SALT = b"\x00" * 16
_DUMMY_HASH = _hash_password("dummy-password", _DUMMY_SALT)


# ---------------------------------------------------------------------------
# Lockout (brute-force protection)
# ---------------------------------------------------------------------------

def _lock_key(identifier: str, scope: str = "login") -> str:
    return f"{scope}:{identifier.strip().lower()}"


def lockout_remaining(identifier: str, scope: str = "login") -> int:
    """Seconds left on this identifier's lockout (0 if not locked)."""
    with get_conn() as conn:
        row = conn.execute("SELECT locked_until FROM login_attempts WHERE key = ?",
                           (_lock_key(identifier, scope),)).fetchone()
    if row is None:
        return 0
    return max(0, int(row["locked_until"] - time.time()))


def _record_failure(identifier: str, scope: str = "login"):
    key = _lock_key(identifier, scope)
    with get_conn() as conn:
        row = conn.execute("SELECT fails, locked_until FROM login_attempts WHERE key = ?", (key,)).fetchone()
        fails = (row["fails"] if row else 0) + 1
        locked_until = 0.0
        if fails >= MAX_FAILED_ATTEMPTS:
            locked_until = time.time() + LOCKOUT_SECONDS
            fails = 0  # counter restarts once the lockout has been applied
        conn.execute(
            "INSERT INTO login_attempts (key, fails, locked_until) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET fails = excluded.fails, locked_until = excluded.locked_until",
            (key, fails, locked_until),
        )


def _clear_failures(identifier: str, scope: str = "login"):
    with get_conn() as conn:
        conn.execute("DELETE FROM login_attempts WHERE key = ?", (_lock_key(identifier, scope),))


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_officer(full_name: str, officer_id: str, email: str, password: str, role: str,
                      security_question: str = None, security_answer: str = None,
                      invite_code: str = "", expected_invite_code: str = None):
    """Create a new officer account. Returns (success: bool, message: str).

    Senior roles (SENIOR_ROLES) can co-sign High-risk escalations, so they
    cannot be self-selected: the caller must supply the administrator's
    `expected_invite_code` (from st.secrets / environment) and the officer
    must enter a matching `invite_code`. If no expected code is configured,
    senior accounts cannot be created through the app at all.

    security_question/security_answer are optional for backward compatibility,
    but an account without them cannot use self-service password reset later -
    the registration form should always collect them for new accounts."""
    if not all([full_name.strip(), officer_id.strip(), email.strip(), password, role.strip()]):
        return False, "All fields are required."
    officer_id, email, role = officer_id.strip(), email.strip().lower(), role.strip()
    if role not in ALL_ROLES:
        return False, "Unknown role."
    if not _OFFICER_ID_RE.match(officer_id):
        return False, "Officer ID must be 3-40 characters: letters, digits, '.', '_' or '-' (no '@' or spaces)."
    if not _EMAIL_RE.match(email):
        return False, "Please enter a valid email address."
    if len(password) < 8:
        return False, "Password must be at least 8 characters."
    if password.lower() in (officer_id.lower(), email):
        return False, "Password must not be the same as your Officer ID or email."

    if role in SENIOR_ROLES:
        if not expected_invite_code:
            return False, ("Senior roles can only be created by an administrator - no invite code is "
                           "configured for this deployment.")
        if not secrets.compare_digest((invite_code or "").strip(), expected_invite_code):
            return False, "Invalid invite code for a senior role."

    salt = secrets.token_bytes(16)
    pw_hash = _hash_password(password, salt)

    answer_hash = answer_salt = None
    if security_question and security_answer:
        answer_salt = secrets.token_bytes(16)
        # Normalize case/whitespace so the answer isn't unreasonably strict
        answer_hash = _hash_password(security_answer.strip().lower(), answer_salt)

    with get_conn() as conn:
        clash = conn.execute(
            "SELECT 1 FROM officers WHERE lower(officer_id) = lower(?) OR email = ?", (officer_id, email)
        ).fetchone()
        if clash:
            return False, "An officer with this Officer ID or email already exists."
        try:
            conn.execute(
                "INSERT INTO officers (officer_id, full_name, email, password_hash, salt, role, created_at, "
                "security_question, security_answer_hash, security_answer_salt) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (officer_id, full_name.strip(), email, pw_hash, salt.hex(), role,
                 zim_now_str(), security_question, answer_hash, answer_salt.hex() if answer_salt else None),
            )
        except sqlite3.IntegrityError:
            return False, "An officer with this Officer ID or email already exists."
    return True, "Account created. You can now log in."


# ---------------------------------------------------------------------------
# Password reset
# ---------------------------------------------------------------------------

def get_security_question(email_or_id: str):
    """
    Always returns a question string, never None, so the reset screen
    cannot be used to discover which accounts exist: an unknown (or
    question-less) account gets a deterministic decoy question derived
    from the identifier. reset_password() then fails with the same generic
    message in every failure case.
    """
    ident = email_or_id.strip()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT security_question FROM officers WHERE email = ? OR officer_id = ?",
            (ident.lower(), ident),
        ).fetchone()
    if row is not None and row["security_question"]:
        return row["security_question"]
    idx = int(hashlib.sha256(ident.lower().encode("utf-8")).hexdigest()[:8], 16) % len(SECURITY_QUESTIONS)
    return SECURITY_QUESTIONS[idx]


_GENERIC_RESET_FAILURE = ("Reset failed: the answer is incorrect, or this account cannot use self-service "
                          "reset. Contact your administrator if you need help.")


def reset_password(email_or_id: str, security_answer: str, new_password: str):
    """
    Self-service password reset via security question - no email/SMS
    infrastructure required. Locked out after repeated wrong answers.
    Returns (success: bool, message: str).
    """
    ident = email_or_id.strip()
    wait = lockout_remaining(ident, "reset")
    if wait:
        return False, f"Too many failed attempts. Try again in {wait // 60 + 1} minute(s)."
    if len(new_password) < 8:
        return False, "New password must be at least 8 characters."

    ok = False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM officers WHERE email = ? OR officer_id = ?", (ident.lower(), ident),
        ).fetchone()
        if row is not None and row["security_answer_hash"]:
            salt = bytes.fromhex(row["security_answer_salt"])
            ok, _ = _check_password(security_answer.strip().lower(), salt, row["security_answer_hash"])
        else:
            _check_password("x", _DUMMY_SALT, _DUMMY_HASH)  # equalise timing
        if ok:
            new_salt = secrets.token_bytes(16)
            conn.execute(
                "UPDATE officers SET password_hash = ?, salt = ? WHERE officer_id = ?",
                (_hash_password(new_password, new_salt), new_salt.hex(), row["officer_id"]),
            )
    if not ok:
        _record_failure(ident, "reset")
        return False, _GENERIC_RESET_FAILURE
    _clear_failures(ident, "reset")
    _clear_failures(ident, "login")
    return True, "Password reset successfully. You can now log in with your new password."


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

def verify_login(email_or_id: str, password: str):
    """
    Returns the officer record (dict, no password/security-answer hashes)
    on success, or None on failure or while the account is locked out
    (see lockout_remaining() to tell the two apart). This is the ONLY
    function in the application that establishes an authenticated officer
    identity.
    """
    ident = email_or_id.strip()
    if lockout_remaining(ident, "login"):
        return None

    matched = False
    row = None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM officers WHERE email = ? OR officer_id = ?", (ident.lower(), ident),
        ).fetchone()
        if row is None:
            _check_password(password, _DUMMY_SALT, _DUMMY_HASH)  # equalise timing
        else:
            matched, iterations = _check_password(password, bytes.fromhex(row["salt"]), row["password_hash"])
            if matched and iterations < PBKDF2_ITERATIONS:
                # Transparent upgrade of a legacy hash to the current work factor
                conn.execute(
                    "UPDATE officers SET password_hash = ? WHERE officer_id = ?",
                    (_hash_password(password, bytes.fromhex(row["salt"])), row["officer_id"]),
                )

    if not matched:
        _record_failure(ident, "login")
        return None
    _clear_failures(ident, "login")
    return _public(row)


def get_officer(officer_id: str):
    """Look up an officer's public record by ID (no password fields)."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM officers WHERE officer_id = ?", (officer_id,)).fetchone()
    return None if row is None else _public(row)


def list_officers_by_roles(roles):
    """
    Returns public records (no password fields) for every officer whose
    role is in `roles` - used to populate a "route to" dropdown when an
    officer escalates a High-risk transaction and wants to direct the
    co-signature request to a specific senior colleague, rather than
    leaving it open to anyone with a qualifying role.
    """
    roles = list(roles)
    if not roles:
        return []
    placeholders = ", ".join("?" for _ in roles)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM officers WHERE role IN ({placeholders}) ORDER BY full_name ASC", tuple(roles)
        ).fetchall()
    return [_public(r) for r in rows]
