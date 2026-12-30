"""TEST-ONLY fixtures. Nothing here is imported by the production code path."""
from __future__ import annotations

import asyncio
import socket
import tempfile
from pathlib import Path

from voice_hermes.backend import Backend, BackendError, BackendSession
from voice_hermes.config import Config


class FakeSession(BackendSession):
    def __init__(self, profile, session_id):
        self.profile, self.session_id = profile, session_id
        self.events: asyncio.Queue = asyncio.Queue()
        self.submits, self.interrupts, self.approvals = [], 0, []
        self.contexts: list = []  # voice_context passed with each submit (Live delegations only)
        self.close_gate = None  # optional asyncio.Event a test holds to make close() hang
        self.closed = False
        self.deleted = False  # must stay False: End call never deletes a conversation
        self.quick = False
        self.open_delay = 0.0
        self.transcripts: list = ["hello there"]
        self.transcribe_delay: list = []

    async def next_event(self):
        return await self.events.get()

    async def transcribe(self, pcm16, sample_rate=16000):
        text = self.transcripts.pop(0) if self.transcripts else ""
        if self.transcribe_delay:
            await asyncio.sleep(self.transcribe_delay.pop(0))
        return text

    async def submit(self, text, interrupted=False, voice_context=None):
        self.submits.append((text, interrupted))
        self.contexts.append(voice_context)

    async def interrupt(self):
        self.interrupts += 1

    async def approve(self, request_id, choice):
        self.approvals.append((request_id, choice))

    async def close(self):
        if self.close_gate is not None:
            await self.close_gate.wait()
        self.closed = True


class FakeBackend(Backend):
    def __init__(self):
        self.data = {"alpha": [{"id": "sess-a1", "title": "Alpha chat"}], "beta": [{"id": "sess-b1", "title": "Beta chat"}]}
        self.opened: list = []
        self.sessions: list = []
        self.quick_opened: list = []  # (profile, requested session id) of every quick open
        self.quick_n = 0
        self.quick_open_error = None  # set to a message to simulate the gateway failing to open a quick conversation
        self.live_opened: list = []  # (profile, requested session id) of every Live delegation open
        self.live_n = 0
        self.live_open_error = None
        self.live_open_gate = None
        self.open_gate = None  # optional asyncio.Event a test holds to widen a race window
        self.live_context_calls: list = []  # query passed to each live_context read
        self.live_context_result = {"sections": {}, "unavailable": []}  # what the read-only context reader returns
        self.live_context_error = None
        self.live_context_gate = None
        self.live_created_id = None  # a gateway id the worker announced BEFORE the open resolved
        self.live_open_fail_after_created = None  # raise this after announcing it
        self.memory_calls: list = []  # (profile, request) of every opt-in Quick memory job

    async def quick_memory(self, profile, request):
        self.memory_calls.append((profile, request))
        return {"status": "ok", "facts": {}}

    async def list_profiles(self):
        return [{"name": n, "label": n} for n in self.data]

    async def list_sessions(self, profile):
        if profile not in self.data:
            raise BackendError("unknown profile")
        return list(self.data[profile])

    async def live_context(self, query=None):
        self.live_context_calls.append(query)
        if self.live_context_gate is not None:
            await self.live_context_gate.wait()
        if self.live_context_error:
            raise BackendError(self.live_context_error)
        return self.live_context_result

    async def open(self, profile, session_id, quick=False, live=False, on_created=None):
        if live:
            self.live_opened.append((profile, session_id))
            if self.live_created_id and on_created:
                on_created(self.live_created_id)
            if self.live_open_fail_after_created:
                raise BackendError(self.live_open_fail_after_created)
            if self.live_open_gate is not None:
                await self.live_open_gate.wait()
            if self.live_open_error:
                raise BackendError(self.live_open_error)
            if session_id is None:
                self.live_n += 1
            s = FakeSession(profile, session_id or "livegw-%d" % self.live_n)
            s.quick = s.live = True
            self.sessions.append(s)
            return s
        if quick:
            self.quick_opened.append((profile, session_id))
            if self.open_gate is not None:
                await self.open_gate.wait()
            if self.quick_open_error:
                raise BackendError(self.quick_open_error)
            if session_id is None:
                self.quick_n += 1
            s = FakeSession(profile, session_id or "quick-%d" % self.quick_n)
            s.quick = True
            self.sessions.append(s)
            return s
        self.opened.append((profile, session_id))
        s = FakeSession(profile, session_id or "sess-new")
        self.sessions.append(s)
        return s


class FakeTts:
    def __init__(self):
        self.spoken: list = []
        self.delay = 0.0

    async def synth(self, text):
        self.spoken.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        return b"MP3:" + text.encode()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_config(**kw) -> Config:
    state = Path(tempfile.mkdtemp(prefix="vh-test-"))
    base = dict(port=free_port(), state_dir=state, secure_cookie=False, heartbeat_timeout=5.0,
                scrypt_n=2 ** 10, setup_port=free_port())  # cheap scrypt for tests only
    base.update(kw)
    return Config(**base)


OWNER_USER = "owner"
OWNER_PASSWORD = "correct horse battery staple"


def enroll_owner(cfg: Config, username: str = OWNER_USER, password: str = OWNER_PASSWORD) -> None:
    """Test-only: create the owner row directly (production enrollment is the separate loopback setup server)."""
    from voice_hermes import accounts
    accounts.AccountDB(cfg.state_dir).create_owner(username, accounts.hash_password(password, cfg.scrypt_n))
