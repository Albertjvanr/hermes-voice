"""Durable owner account, session and login-throttle storage (SQLite) plus password hashing.

Security properties (all covered by tests/test_auth.py):
* state dir 0700, database file 0600;
* passwords: salted scrypt (hashlib/OpenSSL), parameters stored with each hash; never stored or logged in clear;
* sessions: only SHA-256 of the random session token is stored (plus the CSRF token); the raw token exists only
  in the browser cookie and in request-scoped in-memory objects;
* exactly one owner row (id is CHECK-constrained to 1), so concurrent / repeated enrollment cannot create two.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
PASSWORD_MIN, PASSWORD_MAX = 12, 128
SCRYPT_R, SCRYPT_P = 8, 1
SCRYPT_MAXN = 2 ** 17  # refuse absurd stored parameters

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  username TEXT NOT NULL,
  pw_hash TEXT NOT NULL,
  created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  csrf TEXT NOT NULL,
  created REAL NOT NULL,
  expires REAL NOT NULL,
  remember INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sessions_expires ON sessions (expires);
CREATE TABLE IF NOT EXISTS throttle (
  key TEXT PRIMARY KEY,
  count INTEGER NOT NULL,
  window_start REAL NOT NULL
);
"""


class AccountError(ValueError):
    """User-correctable enrollment problem; the message is safe to show."""


class OwnerExists(AccountError):
    pass


# -- validation ------------------------------------------------------------------------------

def normalize_username(value) -> str | None:
    """Lower-cased username if valid (3-32 chars: letters, digits, . _ -; must start alphanumeric), else None."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    return v if USERNAME_RE.match(v) else None


def password_problem(value, username: str | None = None) -> str | None:
    if not isinstance(value, str):
        return "Password must be text."
    if len(value) < PASSWORD_MIN:
        return "Password must be at least %d characters." % PASSWORD_MIN
    if len(value) > PASSWORD_MAX:
        return "Password must be at most %d characters." % PASSWORD_MAX
    if "\x00" in value:
        return "Password contains an unsupported character."
    if username and value.strip().lower() == username:
        return "Password must not be the same as the username."
    return None


# -- hashing (CPU heavy: call from an executor, never on the event loop) -----------------------

def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str, n: int = 2 ** 17) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P, maxmem=256 * 2 ** 20, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (n, SCRYPT_R, SCRYPT_P, _b64(salt), _b64(dk))


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, dk = stored.split("$")
        n, r, p = int(n), int(r), int(p)
        if scheme != "scrypt" or not (2 <= n <= SCRYPT_MAXN) or r != SCRYPT_R or p != SCRYPT_P:
            return False
        want = base64.b64decode(dk)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=n, r=r, p=p,
                             maxmem=256 * 2 ** 20, dklen=len(want))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError, OverflowError):
        return False


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def owner_scope(state_dir):
    """Stable across sessions, separate on re-enrollment. No password or session data."""
    uri = (Path(state_dir) / 'auth.db').absolute().as_uri() + '?mode=ro'
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=.5)) as c:
        row = c.execute('SELECT username, created FROM owner WHERE id = 1').fetchone()
    if row is None:
        raise ValueError('no enrolled owner')
    return hashlib.sha256(f'{row[0]}:{row[1]!r}'.encode()).hexdigest()


class AccountDB:
    def __init__(self, state_dir, clock=time.time):
        self.state_dir, self.clock = Path(state_dir), clock
        self.path = self.state_dir / "auth.db"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        c = sqlite3.connect(self.path, timeout=10)
        try:
            c.executescript(SCHEMA)  # idempotent; executescript manages its own transaction
        finally:
            c.close()
        # The old single-use bootstrap login no longer exists. Remove a leftover file without reading it.
        with contextlib.suppress(OSError):
            (self.state_dir / "bootstrap.json").unlink()

    @contextlib.contextmanager
    def _tx(self):
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")
        finally:
            c.close()

    # -- owner ---------------------------------------------------------------------------------
    def owner(self):
        """(username, pw_hash) or None. Re-read every call, so enrollment by another process is seen at once."""
        with self._tx() as c:
            row = c.execute("SELECT username, pw_hash FROM owner WHERE id = 1").fetchone()
        return tuple(row) if row else None

    def has_owner(self) -> bool:
        return self.owner() is not None

    def create_owner(self, username: str, pw_hash: str) -> None:
        """Insert the single owner in one transaction; raises OwnerExists if one is already enrolled."""
        try:
            with self._tx() as c:
                c.execute("INSERT INTO owner (id, username, pw_hash, created) VALUES (1, ?, ?, ?)",
                          (username, pw_hash, self.clock()))
        except sqlite3.IntegrityError:
            raise OwnerExists("This account is already set up.") from None

    # -- sessions ------------------------------------------------------------------------------
    def add_session(self, raw: str, csrf: str, expires: float, remember: bool, max_total: int, max_remembered: int) -> None:
        now = self.clock()
        with self._tx() as c:
            c.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
            c.execute("INSERT INTO sessions (token_hash, csrf, created, expires, remember) VALUES (?, ?, ?, ?, ?)",
                      (token_hash(raw), csrf, now, expires, int(remember)))
            if remember:
                c.execute("DELETE FROM sessions WHERE token_hash IN (SELECT token_hash FROM sessions WHERE remember = 1 "
                          "ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)", (max_remembered,))
            c.execute("DELETE FROM sessions WHERE token_hash IN (SELECT token_hash FROM sessions "
                      "ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)", (max_total,))

    def get_session(self, raw: str):
        """(csrf, expires, remember) for a live session, else None. Expired rows are deleted."""
        h = token_hash(raw)
        with self._tx() as c:
            row = c.execute("SELECT csrf, expires, remember FROM sessions WHERE token_hash = ?", (h,)).fetchone()
            if row is None:
                return None
            if row[1] <= self.clock():
                c.execute("DELETE FROM sessions WHERE token_hash = ?", (h,))
                return None
        return row[0], row[1], bool(row[2])

    def revoke_session(self, raw: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(raw),))

    def session_count(self) -> int:
        with self._tx() as c:
            return c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    # -- login throttle (persisted so a restart does not reset it) -------------------------------
    def throttle_blocked(self, key: str, limit: int, window: float) -> bool:
        with self._tx() as c:
            row = c.execute("SELECT count, window_start FROM throttle WHERE key = ?", (key,)).fetchone()
            if row is None:
                return False
            if self.clock() - row[1] >= window:
                c.execute("DELETE FROM throttle WHERE key = ?", (key,))
                return False
            return row[0] >= limit

    def throttle_hit(self, key: str, window: float) -> None:
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT count, window_start FROM throttle WHERE key = ?", (key,)).fetchone()
            if row is None or now - row[1] >= window:
                c.execute("INSERT OR REPLACE INTO throttle (key, count, window_start) VALUES (?, 1, ?)", (key, now))
            else:
                c.execute("UPDATE throttle SET count = count + 1 WHERE key = ?", (key,))

    def throttle_clear(self, *keys: str) -> None:
        with self._tx() as c:
            for k in keys:
                c.execute("DELETE FROM throttle WHERE key = ?", (k,))
