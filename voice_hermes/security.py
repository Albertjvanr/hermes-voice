"""Auth sessions, origin/host checks and rate limiting."""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from .accounts import AccountDB

COOKIE = "vh_session"
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class RateLimiter:
    """Sliding-window limiter keyed by an arbitrary string."""

    def __init__(self, limit: int, window: float, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.hits: dict = defaultdict(deque)

    def _trim(self, key: str) -> deque:
        now = self.clock()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def allow(self, key: str) -> bool:
        q = self._trim(key)
        if len(q) >= self.limit:
            return False
        q.append(self.clock())
        return True

    def hit(self, key: str) -> None:
        self._trim(key).append(self.clock())

    def blocked(self, key: str) -> bool:
        return len(self._trim(key)) >= self.limit


@dataclass
class AuthSession:
    """Request-scoped view of a session. ``sid`` is the raw cookie token, held in memory only (never persisted)."""
    sid: str
    csrf: str
    expires: float
    remember: bool = False

    @property
    def limiter_key(self) -> str:
        return hashlib.sha256(self.sid.encode()).hexdigest()[:16]


class AuthStore:
    """Durable sessions. Only SHA-256(token) and the CSRF token are written to disk."""

    def __init__(self, ttl: float, clock=time.time, db: AccountDB | None = None, remember_ttl: float = 30 * 86400,
                 max_sessions: int = 30, max_remembered: int = 8, state_dir=None):
        self.ttl, self.remember_ttl, self.clock = ttl, remember_ttl, clock
        self.max_sessions, self.max_remembered = max_sessions, max_remembered
        self.db = db or AccountDB(state_dir, clock)

    def create(self, remember: bool = False) -> AuthSession:
        ttl = self.remember_ttl if remember else self.ttl
        s = AuthSession(secrets.token_urlsafe(32), secrets.token_urlsafe(32), self.clock() + ttl, bool(remember))
        self.db.add_session(s.sid, s.csrf, s.expires, s.remember, self.max_sessions, self.max_remembered)
        return s

    def get(self, sid):
        if not sid or not isinstance(sid, str) or len(sid) > 256:
            return None
        row = self.db.get_session(sid)
        return AuthSession(sid, row[0], row[1], row[2]) if row else None

    def revoke(self, sid) -> None:
        if sid and isinstance(sid, str):
            self.db.revoke_session(sid)


# -- origin / host ----------------------------------------------------------------------------

def origin_allowed(origin, allowed) -> bool:
    if not origin:
        return False
    try:
        p = urlsplit(origin)
    except ValueError:
        return False
    norm = f"{p.scheme}://{p.netloc}".lower()
    return norm in {a.lower() for a in allowed} and not p.path.strip("/")


def host_allowed(host, allowed) -> bool:
    return bool(host) and host.lower() in allowed
