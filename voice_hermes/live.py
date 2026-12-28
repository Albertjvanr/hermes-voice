"""GPT-Live (QUICK ONLY) trial: server-owned websocket relay between the browser and the OpenAI Live API.

Scope and honesty
* Disabled by default AND behind a source-level hard gate (`PROVIDER_ACCEPTANCE_VERIFIED`, UNVERIFIED_PROVIDER_ACCEPTANCE):
  the environment flag and the operator readiness record can never enable it on their own. Nothing here claims real Live
  works without supervised provider acceptance.
* The project API key is read from the server environment only when a Live call starts and never leaves this module.
  The browser can only send mic audio, mute, ping, end and approval answers. It can never send provider events,
  provider config, tool results or delegation ids/text: those come only from verified provider events.
* "Client delegation" mode: GPT-Live talks casually by itself; anything it delegates is run on the REAL default
  (Hermes) gateway profile in a Live-only gateway session (separate from normal and Quick), with that backend's
  ordinary approvals and cancellation. Casual Live chatter is kept in this app's own Live history only; it is NOT
  synced into Hermes memory. The voice model starts from a bounded read-only snapshot of Hermes' persona and memory
  (`livecontext.py`, read by the worker); it never writes memory itself.
* No silent fallback: when Live is unavailable the call fails with a sanitized reason before the microphone is used.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import WSMsgType

from . import livecontext
from .backend import BackendError
from .quick import QUICK_PROFILE

log = logging.getLogger("voice_hermes.live")

LIVE_PROFILE = QUICK_PROFILE  # delegation always runs on the real default (Hermes) profile
LIVE_NAME = "Hermes"
LIVE_LABEL = "Live trial · GPT-Live"
KEY_ENVS = ("VOICE_TOOLS_OPENAI_KEY", "OPENAI_API_KEY")  # names only; values are read at call start, never stored
SAMPLE_RATE = 16000
APPROVAL_CHOICES = ("once", "session", "always", "deny")
DELEGATION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")
MAX_HISTORY_SEGMENTS = 40
MAX_SEGMENT_CHARS = 1000
MAX_SEED_CHARS = 16000
MAX_SEED_MESSAGES = 128
MAX_AUDIO_CHUNK = 64 * 1024
MAX_PROVIDER_AUDIO = 512 * 1024
MAX_DELEGATIONS_PER_CALL = 64  # dedupe ids are never evicted during a call; at this bound the call is ended instead
MAX_FRAGMENTS = 400
MAX_RESUMED_TURNS = 12
MAX_BARGE_INS_PER_CALL = 200  # bound on server-authored barge-in notices per call
_CLEANUPS: set = set()  # strong references: a cleanup that outlives a cancelled handler must not be garbage collected

# HARD GATE (UNVERIFIED_PROVIDER_ACCEPTANCE). The server-side Live engineering is implemented and fixture-tested (bounded
# read-only Hermes persona/memory context, voice-live delegation surface, barge-in, cleanup), but NO real GPT-Live session has
# verified this release. Live therefore stays unavailable, whatever
# the environment flag, the readiness JSON or the provider account holds. Only a source change made AFTER a real, supervised
# provider acceptance run may set this True; it cannot be enabled by configuration.
PROVIDER_ACCEPTANCE_VERIFIED = False
REQUIRED_VERIFICATIONS = ("startup_confirmed", "close_confirmed", "memory_persona_verified", "delegation_verified",
                          "foreground_verified")

INSTRUCTIONS = (
    "You are the voice of Hermes in a live spoken conversation. Keep replies short and natural. "
    "Casual conversation, greetings and simple clarifications you may answer yourself. "
    "Delegate to the backend ANYTHING that needs tools, current or external information, the user's personal data, "
    "memory or remembering something, files, messages, calendar, smart-home or any other action. "
    "Also delegate whenever the user states a durable personal fact, preference, decision or correction, even without "
    "saying 'remember': the backend alone decides what is stored. "
    "Never say you remembered, saved, sent or did something unless the backend reported that result. "
    "If the backend result says it could not do something, say so plainly."
)

# Sanitised, user-facing text per provider/failure code. Provider-supplied text is NEVER shown or logged.
PUBLIC_ERRORS = {
    "credit_balance_exhausted": "The Live provider account has no credit left, so Live cannot start.",
    "insufficient_quota": "The Live provider account has no quota left, so Live cannot start.",
    "rate_limited": "The Live provider is rate limiting requests. Try again later.",
    "auth_failed": "The Live provider did not accept the server's credentials.",
    "provider_unavailable": "The Live provider is unavailable right now.",
    "start_timeout": "The Live provider did not start in time.",
    "provider_error": "The Live provider reported an error.",
    "provider_closed": "The Live provider ended the session.",
    "no_credentials": "Live has no provider credentials configured on the server.",
    "model_mismatch": "The Live provider started a different model than the one requested.",
}
_KNOWN_CODES = {"credit_balance_exhausted", "insufficient_quota", "rate_limit_exceeded", "invalid_api_key"}
_CODE_MAP = {"rate_limit_exceeded": "rate_limited", "invalid_api_key": "auth_failed"}
FATAL_RUNTIME = {"credit_balance_exhausted", "insufficient_quota", "auth_failed"}

STATE_COPY = {
    "disabled": "Live trial is off. Quick Call (the chained engine) is unchanged.",
    "unverified_provider_acceptance": "Live trial is unavailable: UNVERIFIED_PROVIDER_ACCEPTANCE. It has not yet been accepted by a real provider session.",
    "not_validated": "Live trial cannot be enabled: no validated provider session has been recorded yet.",
    "no_credentials": PUBLIC_ERRORS["no_credentials"],
    "quota_exhausted": "Today's Live time allowance is used up.",
    "ready": "Live trial is available.",
}
GAP_ACCEPTANCE = ("UNVERIFIED_PROVIDER_ACCEPTANCE: Live reads a bounded read-only snapshot of Hermes' persona and memory and "
                  "hands real work to Hermes, but no real provider session has verified that yet, so it stays unavailable "
                  "even if the provider account has funds.")
GAP_UNVALIDATED = "No validated real provider session (with memory, delegation and foreground checks) is recorded."
MEMORY_NOTE = ("Live starts from a bounded, read-only snapshot of Hermes' persona and memory notes. Casual Live speech is "
               "kept only in this app's separate Live history and is not synced into Hermes memory. Anything personal, to "
               "remember, correct or forget is handed to Hermes, which keeps its normal memory, tools and approvals.")
BARGE_TEXT = ("The user just started speaking over your last reply, so the part of it they had not yet heard was discarded. "
              "Stop speaking and listen to them. This does not cancel any backend work already running: keep it going "
              "unless the user explicitly asks to stop or change it. If it was only a cough or a short noise, simply "
              "carry on naturally.")


class ProviderError(Exception):
    """Carries only a sanitised code (a key of PUBLIC_ERRORS), never provider text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in PUBLIC_ERRORS else "provider_error"


def sanitize_code(raw) -> str:
    raw = raw if isinstance(raw, str) else ""
    if raw in _KNOWN_CODES:
        return _CODE_MAP.get(raw, raw)
    return "provider_error"


def _ms(v):
    """A provider timestamp in ms, or None (bool/NaN/garbage are not timestamps)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12 else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------------------------------------------
class _Json:
    """0600 atomic JSON file; a corrupt/missing file reads as the default."""

    def __init__(self, path: Path, default):
        self.path, self.default = Path(path), default
        self.lock = threading.RLock()

    def read(self):
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else self.default()
        except (OSError, ValueError):
            return self.default()

    def write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".live-")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class LiveStore:
    """Server-owned durable Live conversation: its own id, text history, gateway delegation session id and usage.

    The browser never sees or supplies any id. Clear retires the conversation (history dropped, gateway id remembered
    as retired so no other mode can ever resume it); long-term memories and gateway history are never touched."""

    def __init__(self, state_dir: Path):
        self._f = _Json(Path(state_dir) / "live.json",
                        lambda: {"current": None, "retired": [], "retired_gateway": [], "usage": {}})

    def _data(self) -> dict:
        d = self._f.read()
        cur = d.get("current")
        if not (isinstance(cur, dict) and isinstance(cur.get("id"), str) and isinstance(cur.get("history"), list)):
            cur = None
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        return {"current": cur,
                "retired": [x for x in d.get("retired", []) if isinstance(x, str)] if isinstance(d.get("retired"), list) else [],
                "retired_gateway": [x for x in d.get("retired_gateway", []) if isinstance(x, str)]
                if isinstance(d.get("retired_gateway"), list) else [],
                "usage": {k: v for k, v in usage.items() if isinstance(k, str) and isinstance(v, (int, float))}}

    def ensure(self) -> str:
        with self._f.lock:
            d = self._data()
            if d["current"] is None:
                d["current"] = {"id": "live-" + uuid.uuid4().hex, "gateway": None, "history": []}
                self._f.write(d)
            return d["current"]["id"]

    def current_id(self):
        with self._f.lock:
            cur = self._data()["current"]
            return cur["id"] if cur else None

    def has_conversation(self) -> bool:
        return self.current_id() is not None

    def gateway_id(self):
        with self._f.lock:
            cur = self._data()["current"]
            gw = cur.get("gateway") if cur else None
            return gw if isinstance(gw, str) else None

    def set_gateway(self, conv_id: str, gateway_id: str) -> bool:
        """Only binds to the conversation that asked for it (a cleared/replaced one is refused)."""
        with self._f.lock:
            d = self._data()
            if not d["current"] or d["current"]["id"] != conv_id:
                return False
            d["current"]["gateway"] = gateway_id
            self._f.write(d)
            return True

    def history(self) -> list:
        with self._f.lock:
            cur = self._data()["current"]
            return [h for h in (cur["history"] if cur else [])
                    if isinstance(h, dict) and h.get("role") in ("user", "assistant") and isinstance(h.get("text"), str)]

    def append(self, conv_id: str, role: str, text: str) -> bool:
        text = text.strip()[:MAX_SEGMENT_CHARS]
        if role not in ("user", "assistant") or not text:
            return False
        with self._f.lock:
            d = self._data()
            if not d["current"] or d["current"]["id"] != conv_id:
                return False  # a late write into a cleared conversation is discarded
            d["current"]["history"] = (d["current"]["history"] + [{"role": role, "text": text}])[-MAX_HISTORY_SEGMENTS:]
            self._f.write(d)
            return True

    def retire(self, conv_id=None) -> bool:
        """Retire `conv_id` (default current): drop its history/seed, remember the ids as retired."""
        with self._f.lock:
            d = self._data()
            cur = d["current"]
            if not cur or (conv_id is not None and cur["id"] != conv_id):
                return False
            d["retired"].append(cur["id"])
            if isinstance(cur.get("gateway"), str) and cur["gateway"] not in d["retired_gateway"]:
                d["retired_gateway"].append(cur["gateway"])
            d["current"] = None
            self._f.write(d)
            return True

    def hide_gateway(self, gateway_id) -> bool:
        """Durably mark a gateway session id as Live-owned/retired (e.g. a session opened too late to be adopted)."""
        if not isinstance(gateway_id, str) or not gateway_id:
            return False
        with self._f.lock:
            d = self._data()
            if gateway_id not in d["retired_gateway"]:
                d["retired_gateway"].append(gateway_id)
                self._f.write(d)
            return True

    def hidden_gateway_ids(self) -> set:
        """Every gateway session that was ever a Live delegation session: normal mode may never list or resume it."""
        with self._f.lock:
            d = self._data()
            ids = set(d["retired_gateway"])
            if d["current"] and isinstance(d["current"].get("gateway"), str):
                ids.add(d["current"]["gateway"])
            return ids

    def is_live_gateway(self, sid) -> bool:
        return isinstance(sid, str) and sid in self.hidden_gateway_ids()

    def used_today(self) -> float:
        with self._f.lock:
            return float(self._data()["usage"].get(_today(), 0))

    def add_usage(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._f.lock:
            d = self._data()
            day = _today()
            d["usage"] = {k: v for k, v in sorted(d["usage"].items())[-30:]}
            d["usage"][day] = float(d["usage"].get(day, 0)) + float(seconds)
            self._f.write(d)

    def seed_input(self) -> list:
        """Saved text history -> provider `session.input` (bounded by message count and characters, newest kept)."""
        out, total = [], 0
        for h in reversed(self.history()):
            text = h["text"][:MAX_SEGMENT_CHARS]
            total += len(text)
            if total > MAX_SEED_CHARS or len(out) >= MAX_SEED_MESSAGES:
                break
            if h["role"] == "user":
                out.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
            else:
                out.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
        return list(reversed(out))


class LiveStatusStore:
    """Runtime outcome notes (sanitised code only) and the operator's validation record."""

    def __init__(self, state_dir: Path):
        self._status = _Json(Path(state_dir) / "live-status.json", dict)
        self._ready = Path(state_dir) / "live-readiness.json"

    def validation(self) -> dict:
        try:
            d = json.loads(self._ready.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def last(self) -> dict:
        d = self._status.read()
        return {k: d.get(k) for k in ("last_error", "last_error_at", "last_final", "last_final_at")}

    def note_error(self, code: str) -> None:
        with self._status.lock:
            d = self._status.read()
            d.update(last_error=code if code in PUBLIC_ERRORS else "provider_error", last_error_at=_now_iso())
            self._status.write(d)

    def note_final(self, final: str) -> None:
        with self._status.lock:
            d = self._status.read()
            d.update(last_final=final, last_final_at=_now_iso())
            self._status.write(d)


def provider_key(environ=None):
    env = os.environ if environ is None else environ
    for name in KEY_ENVS:
        v = env.get(name, "")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def validation_ok(record: dict, model: str) -> bool:
    """A record counts only if an operator-run real session started AND its close was confirmed AND the memory/persona,
    delegation and foreground behaviour were each explicitly verified (startup+close alone is not enough)."""
    return (isinstance(record, dict) and record.get("validated") is True and record.get("model") == model
            and record.get("transport") == "websocket"
            and all(record.get(k) is True for k in REQUIRED_VERIFICATIONS))


def _model_matches(got, wanted: str) -> bool:
    return isinstance(got, str) and (got == wanted or got.startswith(wanted + "-"))


def readiness(cfg, store: LiveStore, status: LiveStatusStore, environ=None) -> dict:
    """Fail-closed availability. `available` is true only when every gate passes; every blocker is explained, sanitised,
    and shown even while the flag is off."""
    rec = status.validation()
    last = status.last()
    validated = validation_ok(rec, cfg.live_model)
    blockers = []
    if not PROVIDER_ACCEPTANCE_VERIFIED:
        blockers.append(GAP_ACCEPTANCE)
    if not validated:
        code = rec.get("error_code") if rec.get("error_code") else last.get("last_error")
        if code and sanitize_code(code) in PUBLIC_ERRORS and sanitize_code(code) != "provider_error":
            blockers.append(PUBLIC_ERRORS[sanitize_code(code)])
        blockers.append(GAP_UNVALIDATED)
    if not cfg.live_trial:
        state = "disabled"
    elif not PROVIDER_ACCEPTANCE_VERIFIED:
        state = "unverified_provider_acceptance"
    elif not validated:
        state = "not_validated"
    elif provider_key(environ) is None:
        state = "no_credentials"
    elif store.used_today() >= cfg.live_daily_seconds:
        state = "quota_exhausted"
    else:
        state = "ready"
    detail = " ".join(blockers) if state != "ready" and blockers else None
    remaining = max(0, int(cfg.live_daily_seconds - store.used_today()))
    return {"enabled_flag": bool(cfg.live_trial), "available": state == "ready", "state": state,
            "message": STATE_COPY[state], "detail": detail, "blockers": blockers if state != "ready" else [],
            "label": LIVE_LABEL, "engine": "gpt-live", "model": cfg.live_model,
            "fallback": "none", "default_engine": "chained",
            "has_conversation": store.has_conversation(), "max_call_seconds": int(cfg.live_max_seconds),
            "daily_seconds_remaining": remaining, "memory": MEMORY_NOTE}


# ---------------------------------------------------------------------------------------------------------------
class LiveProvider:  # interface
    async def connect(self, timeout: float):  # pragma: no cover
        raise NotImplementedError


class WsProvider(LiveProvider):
    """The real OpenAI Live websocket. Not exercised by the unit tests (they use fakes); never run unattended."""

    def __init__(self, url: str, key_fn=provider_key):
        self.url, self.key_fn = url, key_fn

    async def connect(self, timeout: float):
        import aiohttp
        key = self.key_fn()
        if not key:
            raise ProviderError("no_credentials")
        http = aiohttp.ClientSession()
        try:
            ws = await http.ws_connect(self.url, headers={"Authorization": "Bearer " + key}, timeout=timeout,
                                       max_msg_size=4 * 1024 * 1024, heartbeat=None)
        except aiohttp.WSServerHandshakeError as exc:
            await http.close()
            raise ProviderError("auth_failed" if exc.status in (401, 403) else
                                "rate_limited" if exc.status == 429 else
                                "insufficient_quota" if exc.status == 402 else "provider_unavailable")
        except Exception:
            await http.close()
            raise ProviderError("provider_unavailable")
        except BaseException:  # CancelledError (clear / logout / timeout mid-connect): never leak the HTTP session
            await asyncio.shield(http.close())
            raise
        return WsConn(http, ws)


class WsConn:
    def __init__(self, http, ws):
        self.http, self.ws = http, ws

    async def send(self, event: dict) -> None:
        await self.ws.send_str(json.dumps(event))

    async def recv(self):
        """Next provider event (dict), or None when the transport is gone."""
        while True:
            msg = await self.ws.receive()
            if msg.type == WSMsgType.TEXT:
                try:
                    ev = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    return ev
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                return None

    async def close(self) -> None:
        try:
            await self.ws.close()
        finally:
            await self.http.close()


# ---------------------------------------------------------------------------------------------------------------
class LiveCall:
    """One Live call. Shares the surface VoiceCall exposes to app.py: auth_sid, terminate(), cleaned, run()."""

    def __init__(self, ws, cfg, provider, backend, store: LiveStore, status: LiveStatusStore, conv_id: str,
                 auth_ok, auth_sid, epoch_ok, max_seconds: float):
        self.ws, self.cfg, self.provider, self.backend = ws, cfg, provider, backend
        self.store, self.status, self.conv_id = store, status, conv_id
        self.auth_ok, self.auth_sid, self.epoch_ok = auth_ok, auth_sid, epoch_ok
        self.max_seconds = max_seconds
        self.cleaned = asyncio.Event()
        self.abort = asyncio.Event()  # set by terminate(): cancels a pending connect/start
        self.end_reason = None
        self.conn = None
        self.started = False
        self.provider_done = asyncio.Event()  # session.closed seen, or the transport vanished
        self.final = None  # "confirmed" | "unconfirmed" once known
        self.provider_usage = 0.0
        self.t0 = None
        self.closing = False
        self.muted = False
        self.tasks: set = set()
        self.segments: list = []  # [{role, text, saved}] in order (UI + saving)
        self.frags: list = []  # flat transcript fragments with provider timestamps (delegation context)
        self.tseq = 0
        self.deleg_used_seq = 0  # newest user fragment a delegation already consumed (never re-run the same request)
        self.resumed = [{"role": h["role"], "text": h["text"]} for h in store.history()[-MAX_RESUMED_TURNS:]]
        self.seen_deleg: set = set()  # provider delegation ids seen this call; never evicted (bounded by a call limit)
        self.start_sent = False  # session.start left this process: the provider may be billing from here on
        self.start_rejected = False  # the provider answered startup with an error: nothing to close
        self.effective_model = None  # the model the provider itself reported in session.started
        self._open_task = None  # backend.open runs here (not in self.tasks) so a cancel cannot orphan its session
        self._open_gid = None
        self._late: set = set()
        self.seq = 0
        self.event_n = 0
        # delegation lane (one in flight)
        self.sess = None
        self.deleg = None  # {"id", "reply"}
        self.draining = False
        self.lane_broken = False
        self.drained = asyncio.Event()
        self.drained.set()
        self.pending_approvals: dict = {}
        self.backend_pump = None
        self.deleg_timer = None
        self.context_ok = True  # the persona/memory snapshot was read for this call
        self.ctx_hash = None  # digest of the last refreshable context the provider has (startup or refresh)
        self.barge_n = 0
        self.barge_last = None
        self._cleanup_task = None

    # -- helpers ------------------------------------------------------------------------------------------
    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    async def send(self, **msg) -> None:
        if not self.ws.closed:
            try:
                await self.ws.send_json(msg)
            except (ConnectionError, RuntimeError):
                pass

    def _eid(self, prefix: str) -> str:
        self.event_n += 1
        return "%s_%d" % (prefix, self.event_n)

    async def _provider_send(self, event: dict) -> None:
        if self.conn is not None and not self.provider_done.is_set():
            await self.conn.send(event)

    async def terminate(self, reason: str) -> None:
        """Server-side end (sign-out, Clear, auth expiry): stop connecting, tell the client, close the socket."""
        if self.end_reason is None:
            self.end_reason = reason
        self.abort.set()
        await self.send(type="closed", reason=reason)
        try:
            await self.ws.close()
        except Exception:
            pass

    def _valid(self) -> bool:
        return not self.abort.is_set() and self.auth_ok() and self.epoch_ok() and not self.ws.closed

    # -- startup ------------------------------------------------------------------------------------------
    def _secrets(self) -> tuple:
        return tuple(v.strip() for v in (os.environ.get(k, "") for k in KEY_ENVS) if isinstance(v, str) and len(v.strip()) >= 6)

    def _digest(self, text):
        return hashlib.sha256(text.encode()).hexdigest() if text else None

    async def _load_context(self) -> str:
        """Read-only Hermes persona/memory snapshot, bounded, BEFORE the provider is contacted (nothing is billed while it
        loads). Failure or timeout is not fatal: the call starts with an honest 'unavailable' note and says so. Raises
        ProviderError only when the call is aborted meanwhile."""
        query = next((r["text"] for r in reversed(self.resumed) if r["role"] == "user" and r["text"].strip()), None)
        task = asyncio.ensure_future(self.backend.live_context(query))
        aborted = asyncio.ensure_future(self.abort.wait())
        try:
            await asyncio.wait({task, aborted}, return_when=asyncio.FIRST_COMPLETED, timeout=self.cfg.live_context_timeout)
            if self.abort.is_set():
                raise ProviderError("provider_closed")
            ctx = task.result() if task.done() and not task.cancelled() and task.exception() is None else None
            if task.done() and not task.cancelled() and task.exception() is not None:
                log.warning("live context read failed: %s", type(task.exception()).__name__)
            elif not task.done():
                log.warning("live context read timed out")
        finally:
            aborted.cancel()
            if not task.done():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, aborted, return_exceptions=True))
        if ctx is None:
            self.context_ok = False
            return livecontext.unavailable_context()
        text, meta = livecontext.compose_context(ctx, self._secrets())
        self.context_ok = not meta["unavailable"]
        self.ctx_hash = self._digest("\n".join(livecontext.compose_refresh(ctx, self._secrets())))
        return text

    def _session_config(self, context: str = "") -> dict:
        instructions = INSTRUCTIONS if not context else livecontext.clip_bytes(
            INSTRUCTIONS + "\n\n" + context, livecontext.MAX_INSTRUCTION_BYTES)  # documented cap: 16,384 tokens; bytes >= tokens
        session = {"model": self.cfg.live_model, "instructions": instructions,
                   "audio": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE}, "output": {"voice": "marin"}},
                   "delegation": {"type": "client"}, "store": False}  # never rely on the provider default for storage
        seed = self.store.seed_input()
        if seed:
            session["input"] = seed
        return {"type": "session.start", "event_id": "start_1", "session": session}

    async def _reap_connect(self, connect) -> None:
        """Cancel (if still pending) and collect a connect attempt; a connection that completed anyway is kept in
        self.conn so cleanup closes it."""
        connect.cancel()
        await asyncio.gather(connect, return_exceptions=True)
        if connect.done() and not connect.cancelled() and connect.exception() is None and self.conn is None:
            self.conn = connect.result()

    async def _startup(self) -> None:
        """Connect + session.start + wait for session.started. Raises ProviderError; the mic is not involved yet."""
        context = await self._load_context()
        deadline = time.monotonic() + self.cfg.live_start_timeout
        connect = asyncio.ensure_future(self.provider.connect(self.cfg.live_start_timeout))
        aborted = asyncio.ensure_future(self.abort.wait())
        try:
            await asyncio.wait({connect, aborted}, return_when=asyncio.FIRST_COMPLETED, timeout=self.cfg.live_start_timeout + 1)
            if connect.done() and not connect.cancelled():
                self.conn = connect.result()  # raises ProviderError
            else:
                await self._reap_connect(connect)  # connected in the same instant: it must still be closed
                raise ProviderError("start_timeout" if not self.abort.is_set() else "provider_closed")
        except BaseException:
            if not connect.done():  # cancelled mid-connect (handler cancelled): still reap, shielded
                await asyncio.shield(self._reap_connect(connect))
            raise
        finally:
            aborted.cancel()
        if self.abort.is_set():
            raise ProviderError("provider_closed")
        self.start_sent = True  # from here the provider may count the session, even if we never see session.started
        try:
            await asyncio.wait_for(self.conn.send(self._session_config(context)), max(0.05, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            raise ProviderError("start_timeout")  # start_sent stays True: cleanup still sends session.close and closes it
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderError("start_timeout")
            recv = asyncio.ensure_future(self.conn.recv())
            aborted = asyncio.ensure_future(self.abort.wait())
            try:
                await asyncio.wait({recv, aborted}, return_when=asyncio.FIRST_COMPLETED, timeout=remaining)
                if not recv.done():
                    recv.cancel()
                    await asyncio.gather(recv, return_exceptions=True)
                    raise ProviderError("provider_closed" if self.abort.is_set() else "start_timeout")
                ev = recv.result()
            finally:
                aborted.cancel()
                if not recv.done():
                    recv.cancel()
            if ev is None:
                self.provider_done.set()  # transport gone: no close possible, finalization cannot be confirmed
                self.final = self.final or "unconfirmed"
                raise ProviderError("provider_unavailable")
            kind = ev.get("type")
            if kind == "session.started":
                self.started = True  # a provider session exists from here (billed): cleanup must close it
                self.t0 = time.monotonic()
                sess = ev.get("session")
                got = sess.get("model") if isinstance(sess, dict) else None
                if not _model_matches(got, self.cfg.live_model):
                    log.warning("live provider started an unexpected or unreported model")
                    raise ProviderError("model_mismatch")
                self.effective_model = got
                return
            if kind == "error":
                self.start_rejected = True
                raise ProviderError(sanitize_code((ev.get("error") or {}).get("code") if isinstance(ev.get("error"), dict) else None))
            if kind == "session.closed":
                u = ev.get("usage")
                if isinstance(u, dict) and isinstance(u.get("seconds"), (int, float)):
                    self.provider_usage = max(self.provider_usage, float(u["seconds"]))
                self.provider_done.set()
                self.final = "confirmed"
                raise ProviderError("provider_closed")
            # anything else before session.started (e.g. session.created / updates) is ignored

    # -- main ---------------------------------------------------------------------------------------------
    async def run(self) -> str:
        reason = "ended"
        pump = watch = limit = None
        try:
            try:
                await self._startup()
            except ProviderError as exc:
                self.end_reason = self.end_reason or ("live_unavailable" if not self.abort.is_set() else None)
                if not self.abort.is_set():
                    self.status.note_error(exc.code)
                    await self.send(type="error", message=PUBLIC_ERRORS[exc.code], code=exc.code)
                    await self.send(type="closed", reason="live_unavailable", code=exc.code)
                return self.end_reason or "live_unavailable"
            if not self._valid():  # signed out / cleared / superseded while the provider was starting
                self.end_reason = self.end_reason or ("signed_out" if not self.auth_ok() else "live_cleared")
                await self.send(type="closed", reason=self.end_reason)
                return self.end_reason
            await self.send(type="ready", mode="live", label=LIVE_LABEL, engine="gpt-live", model=self.effective_model,
                            input_rate=SAMPLE_RATE, output_rate=SAMPLE_RATE, max_seconds=int(self.max_seconds))
            if not self.context_ok:
                await self.send(type="notice", message="Live could not read all of Hermes' persona and memory, so personal "
                                "questions go through Hermes instead.", code="context_unavailable")
            pump = asyncio.create_task(self._provider_pump())
            watch = asyncio.create_task(self._auth_watch())
            limit = asyncio.create_task(self._duration_watch())
            while True:
                if self.provider_done.is_set():
                    reason = "provider_closed"
                    await self.send(type="closed", reason=reason)
                    break
                try:
                    msg = await self.ws.receive(timeout=self.cfg.heartbeat_timeout)
                except asyncio.TimeoutError:
                    reason = "heartbeat_timeout"
                    await self.send(type="closed", reason=reason)
                    break
                if not self.auth_ok():
                    await self.terminate("auth_expired")
                    break
                if msg.type == WSMsgType.TEXT:
                    if len(msg.data) > self.cfg.max_ws_message:
                        reason = "message_too_large"
                        break
                    if await self._on_text(msg.data) == "end":
                        break
                elif msg.type == WSMsgType.BINARY:
                    await self._on_audio(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    reason = "client_closed"
                    break
        finally:
            # Cleanup is its own task, strongly referenced: a cancelled handler (server stop, client drop) must not let it be
            # garbage collected half way, and `cleaned` is what releases the concurrency slot.
            self._cleanup_task = asyncio.ensure_future(self._cleanup(pump, (watch, limit)))
            _CLEANUPS.add(self._cleanup_task)
            self._cleanup_task.add_done_callback(_CLEANUPS.discard)
            await asyncio.shield(self._cleanup_task)
        return self.end_reason or reason

    async def _auth_watch(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.auth_check_interval)
            if not self.auth_ok():
                await self.terminate("auth_expired")
                return

    async def _duration_watch(self) -> None:
        await asyncio.sleep(self.max_seconds)
        self.end_reason = self.end_reason or "duration_limit"
        await self.send(type="closed", reason="duration_limit")
        try:
            await self.ws.close()
        except Exception:
            pass

    # -- client -> provider (an explicit allow-list; nothing is forwarded verbatim) -----------------------------
    async def _on_text(self, raw: str):
        try:
            m = json.loads(raw)
            kind = m["type"]
        except (ValueError, KeyError, TypeError):
            await self.send(type="error", message="bad message")
            return None
        if kind == "ping":
            await self.send(type="pong")
        elif kind == "mute":
            self.muted = bool(m.get("muted"))
            try:
                await self._provider_send({"type": "session.input_audio.mute" if self.muted else "session.input_audio.unmute",
                                           "event_id": self._eid("mute")})
            except Exception:
                log.warning("live mute relay failed")
        elif kind == "approval":
            await self._on_approval(m)
        elif kind == "barge_in":
            await self._barge_in()  # a fixed, server-authored notice: nothing the browser sent is forwarded
        elif kind == "end":
            return "end"
        else:
            await self.send(type="error", message="unsupported message")  # tool results, events, config: all refused
        return None

    async def _barge_in(self) -> None:
        """The browser flushed its queued playback because the user kept speaking. Stopping PLAYBACK is not cancelling
        BACKEND WORK: this only tells the voice model, never touches a running delegation."""
        now = time.monotonic()
        if (self.closing or self.barge_n >= MAX_BARGE_INS_PER_CALL
                or (self.barge_last is not None and now - self.barge_last < self.cfg.live_barge_interval)):
            return
        self.barge_n += 1
        self.barge_last = now
        try:
            await self._provider_send({"type": "session.instructions.append", "event_id": self._eid("barge"),
                                       "delegation_id": None, "content": BARGE_TEXT})
        except Exception:
            log.warning("live barge-in relay failed")

    async def _on_audio(self, data: bytes) -> None:
        if self.muted or self.closing or not data or len(data) > MAX_AUDIO_CHUNK:
            return
        if len(data) % 2:
            data = data[:-1]  # PCM16 must be whole samples
        try:
            await self._provider_send({"type": "session.input_audio.append", "audio": base64.b64encode(data).decode()})
        except Exception:
            log.warning("live audio relay failed")

    async def _on_approval(self, m: dict) -> None:
        rid, choice = m.get("request_id"), m.get("choice")
        allowed = self.pending_approvals.get(rid) if isinstance(rid, str) else None
        if allowed is None or choice not in APPROVAL_CHOICES or choice not in allowed or self.sess is None:
            await self.send(type="error", message="unknown or invalid approval response")
            return
        try:
            await self.sess.approve(rid, choice)
        except Exception:
            await self.send(type="error", message="Could not send that approval response.")
            return
        self.pending_approvals.pop(rid, None)
        await self.send(type="approval_resolved", request_id=rid, choice=choice)

    # -- provider -> client ---------------------------------------------------------------------------------
    async def _provider_pump(self) -> None:
        try:
            while True:
                ev = await self.conn.recv()
                if ev is None or await self._on_provider(ev) == "stop":
                    break
        finally:
            self.provider_done.set()
            if self.final is None:
                self.final = "unconfirmed"
        if not self.closing and self.end_reason is None:  # the provider ended it: tell the browser, wake the loop
            self.end_reason = "provider_closed"
            await self.send(type="closed", reason="provider_closed")
            try:
                await self.ws.close()
            except Exception:
                pass

    async def _on_provider(self, ev: dict):
        kind = ev.get("type")
        if kind == "session.output_audio.delta":
            try:
                audio = base64.b64decode(ev.get("delta", ""), validate=True)
            except (binascii.Error, ValueError, TypeError):
                return None
            if audio and len(audio) <= MAX_PROVIDER_AUDIO and not self.ws.closed and not self.closing:
                try:
                    await self.ws.send_bytes(audio[: len(audio) - len(audio) % 2])
                except (ConnectionError, RuntimeError):
                    pass
        elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
            delta = ev.get("delta")
            if isinstance(delta, str) and delta:
                await self._on_transcript("user" if kind.startswith("session.input") else "assistant", delta[:2000],
                                          _ms(ev.get("start_ms")), _ms(ev.get("end_ms")))
        elif kind == "session.delegation.created":
            d = ev.get("delegation")
            did = d.get("id") if isinstance(d, dict) else None
            if (isinstance(d, dict) and d.get("target") == "client" and isinstance(did, str)
                    and DELEGATION_ID_RE.match(did) and not self.closing):
                if did in self.seen_deleg:
                    log.warning("live duplicate delegation id ignored")  # a repeat must never run a side effect twice
                elif len(self.seen_deleg) >= MAX_DELEGATIONS_PER_CALL:
                    log.warning("live delegation limit reached; ending the call")
                    self.end_reason = self.end_reason or "delegation_limit"
                    await self.send(type="closed", reason="delegation_limit")
                    try:
                        await self.ws.close()
                    except Exception:
                        pass
                else:
                    self.seen_deleg.add(did)
                    self.spawn(self._delegate(did, _ms(ev.get("offset_ms")), self.tseq))
        elif kind == "session.usage.updated":
            u = ev.get("usage")
            if isinstance(u, dict) and isinstance(u.get("seconds"), (int, float)):
                self.provider_usage = max(self.provider_usage, float(u["seconds"]))  # cumulative, not additive
        elif kind == "session.closed":
            u = ev.get("usage")
            if isinstance(u, dict) and isinstance(u.get("seconds"), (int, float)):
                self.provider_usage = max(self.provider_usage, float(u["seconds"]))
            self.final = "confirmed"
            return "stop"
        elif kind == "error":
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            code = sanitize_code(err.get("code"))
            log.warning("live provider error code=%s", code)
            self.status.note_error(code)
            await self.send(type="notice", message=PUBLIC_ERRORS[code], code=code)
            if code in FATAL_RUNTIME and not self.closing:
                self.end_reason = self.end_reason or "live_unavailable"
                await self.send(type="closed", reason="live_unavailable", code=code)
                try:
                    await self.ws.close()
                except Exception:
                    pass
        return None

    async def _on_transcript(self, role: str, delta: str, start=None, end=None) -> None:
        if not self.segments or self.segments[-1]["role"] != role:
            self._save_last()
            self.segments.append({"role": role, "text": "", "saved": False})
            self.segments = self.segments[-12:]
        self.segments[-1]["text"] = (self.segments[-1]["text"] + delta)[:MAX_SEGMENT_CHARS * 2]
        self.tseq += 1
        self.frags.append({"role": role, "text": delta, "start": start, "end": end, "seq": self.tseq})
        self.frags = self.frags[-MAX_FRAGMENTS:]
        await self.send(type="live_transcript", role=role, delta=delta, segment=len(self.segments))

    def _save_last(self) -> None:
        if self.segments and not self.segments[-1]["saved"]:
            seg = self.segments[-1]
            seg["saved"] = True
            self.store.append(self.conv_id, seg["role"], seg["text"])

    # -- delegation (server-verified provider events only) ---------------------------------------------------------
    def _turns(self, cutoff, evseq) -> list:
        """Timeline-ordered turns [{role, text, seq}] from fragments that belong to a delegation at `cutoff` ms.
        Timestamps (not arrival order) decide membership when the provider supplied them; fragments without any are
        kept only if they had arrived when the delegation event did."""
        keep, key = [], 0
        for f in self.frags:
            if f["start"] is not None:
                key = f["start"]
            if cutoff is not None and f["start"] is not None:
                ok = f["start"] <= cutoff
            else:
                ok = f["seq"] <= evseq
            if ok:
                keep.append((key, f["seq"], f))
        keep.sort(key=lambda t: (t[0], t[1]))
        turns = []
        for _, _, f in keep:
            if turns and turns[-1]["role"] == f["role"]:
                turns[-1]["text"] += f["text"]
                turns[-1]["seq"] = max(turns[-1]["seq"], f["seq"])
            else:
                turns.append({"role": f["role"], "text": f["text"], "seq": f["seq"]})
        return turns

    def _compose(self, cutoff=None, evseq=None):
        """-> (prompt, newest_user_seq) or None. Task = the user's latest spoken request up to the delegation's own
        timestamp; context = earlier turns, including history resumed from the previous call. Fails closed when this
        delegation has no new request of its own."""
        turns = self._turns(cutoff, self.tseq if evseq is None else evseq)
        idx = next((i for i in range(len(turns) - 1, -1, -1) if turns[i]["role"] == "user" and turns[i]["text"].strip()), None)
        if idx is None or turns[idx]["seq"] <= self.deleg_used_seq:
            return None
        task = turns[idx]["text"].strip()[:self.cfg.max_text_chars]
        earlier = [{"role": r["role"], "text": r["text"], "seq": 0} for r in self.resumed] + turns[:idx]
        window, total = [], 0
        for seg in reversed(earlier[-6:]):
            line = "%s: %s" % ("User" if seg["role"] == "user" else "Live assistant", seg["text"].strip()[:400])
            total += len(line)
            if total > 1500:
                break
            window.append(line)
        # The spoken context travels as the gateway's own `voice_context` (surface "voice-live"), not inside the prompt text.
        ctx = "\n".join(reversed(window)) if window else None
        # The prompt IS the user's own utterance: the gateway's native voice-live surface adds the context note.
        return (task, turns[idx]["seq"], ctx, task)

    async def _append(self, kind: str, did, content: str) -> None:
        """Documented shape: plain-string `content` <= 500 tokens and a REQUIRED `delegation_id` (null = session-wide). A longer
        text is split at natural boundaries into consecutive appends of <= 500 UTF-8 bytes (<= 500 tokens in any language),
        at most `live_result_chars` bytes in total; the last piece says so if the text was cut."""
        chunks = livecontext.split_bytes(content, livecontext.APPEND_MAX_BYTES,
                                         max(1, min(8, -(-int(self.cfg.live_result_chars) // livecontext.APPEND_MAX_BYTES))))
        for chunk in chunks:
            try:
                await self._provider_send({"type": "session.%s.append" % kind, "event_id": self._eid("res"),
                                           "delegation_id": did, "content": chunk})
            except Exception:
                log.warning("live result relay failed")
                return

    async def _delegate(self, did: str, cutoff=None, evseq=None) -> None:
        if self.deleg is not None or self.draining or self.lane_broken:
            await self._append("commentary", did, "I can't start that yet: the previous request is still being handled."
                               if not self.lane_broken else "Hermes is not available for that request right now.")
            return
        self.deleg = {"id": did, "reply": "", "task": ""}
        await asyncio.sleep(self.cfg.live_settle)  # let the last transcript fragments of the request arrive
        composed = self._compose(cutoff, evseq)
        if composed is None or self.closing or self.deleg is None or self.deleg["id"] != did:
            self.deleg = None
            await self._append("commentary", did, "I didn't catch what to ask. Please say it again.")
            return
        prompt, used, voice_context, task = composed
        self.deleg["task"] = task
        try:
            await self._ensure_backend()
            await self.sess.submit(prompt, interrupted=False, voice_context=voice_context)
            self.deleg_used_seq = max(self.deleg_used_seq, used)  # consumed only once actually handed to Hermes
        except Exception as exc:
            log.warning("live delegation submit failed: %s", type(exc).__name__)
            self.deleg = None
            await self._append("commentary", did, "I could not reach Hermes for that request.")
            return
        await self.send(type="live_delegation", state="working")
        self.deleg_timer = self.spawn(self._deleg_timeout(did))

    def _on_created(self, sid) -> None:
        """The worker announced a NEW gateway session before its open reply: retire its id right away (durably), so even an
        open that is cancelled, times out or loses its worker can never leave an id normal mode could list or resume."""
        if isinstance(sid, str) and sid and sid != self._open_gid:
            self.store.hide_gateway(sid)

    async def _discard_session(self, sess, requested_gid) -> None:
        """A backend session this call opened but will not adopt: a NEW gateway id is durably retired first (so it can
        never surface as a normal topic), then the worker is released."""
        sid = getattr(sess, "session_id", None)
        if isinstance(sid, str) and sid and sid != requested_gid:
            self.store.hide_gateway(sid)
        try:
            await asyncio.wait_for(sess.close(), self.cfg.live_backend_close_timeout)
        except Exception:
            log.exception("live backend discard failed")

    async def _ensure_backend(self) -> None:
        if self.sess is not None:
            return
        if self._open_task is None:
            self._open_gid = self.store.gateway_id()
            # Not in self.tasks: a cancel of this delegation must not abandon a half-finished open (it would create a
            # gateway session nobody owns). Cleanup waits for it and releases whatever it produced.
            self._open_task = asyncio.ensure_future(
                self.backend.open(LIVE_PROFILE, self._open_gid, quick=True, live=True, on_created=self._on_created))
        gid = self._open_gid
        try:
            sess = await asyncio.shield(self._open_task)
        except Exception:
            self._open_task = None
            raise
        self._open_task = None
        if not self._valid() or self.closing or self.store.current_id() != self.conv_id:
            await self._discard_session(sess, gid)  # cleared/signed out while opening: never adopt it
            raise BackendError("live call no longer valid")
        if sess.session_id and sess.session_id != gid and not self.store.set_gateway(self.conv_id, sess.session_id):
            await self._discard_session(sess, gid)
            raise BackendError("live conversation was cleared")
        self.sess = sess
        self.backend_pump = self.spawn(self._backend_events())

    def _late_open(self, fut, gid) -> None:
        if fut.cancelled() or fut.exception() is not None:
            return
        t = asyncio.get_running_loop().create_task(self._discard_session(fut.result(), gid))
        self._late.add(t)
        t.add_done_callback(self._late.discard)

    async def _release_open(self) -> None:
        """Cleanup: an open still in flight is awaited (bounded) and its session released; if it outlives the bound the
        late result is discarded and retired the moment it lands."""
        t, gid = self._open_task, self._open_gid
        if t is None:
            return
        self._open_task = None
        try:
            sess = await asyncio.wait_for(asyncio.shield(t), self.cfg.live_open_release)
        except asyncio.TimeoutError:
            t.add_done_callback(lambda f: self._late_open(f, gid))
            return
        except Exception:
            return  # the open itself failed: the backend already released its worker
        if sess is not self.sess:
            await self._discard_session(sess, gid)

    async def _refresh_context(self, query: str) -> None:
        """After real Hermes work (which may have saved or recalled facts): re-read the read-only snapshot with the request as
        the recall query and append only what changed. Best effort: a failure never affects the spoken result."""
        try:
            ctx = await asyncio.wait_for(self.backend.live_context(query), self.cfg.live_context_timeout)
            chunks = livecontext.compose_refresh(ctx, self._secrets())
            digest = self._digest("\n".join(chunks))
            if not chunks or digest == self.ctx_hash or self.closing:
                return
            self.ctx_hash = digest
            for chunk in chunks:  # factual memory context: thinking.append (not behaviour), session-wide (delegation_id null)
                await self._provider_send({"type": "session.thinking.append", "event_id": self._eid("ctx"),
                                           "delegation_id": None, "content": chunk})
        except Exception as exc:
            log.warning("live context refresh failed: %s", type(exc).__name__)

    async def _deleg_timeout(self, did: str) -> None:
        await asyncio.sleep(self.cfg.live_delegation_timeout)
        if self.deleg is not None and self.deleg["id"] == did and not self.closing:
            await self._abandon(did, "Hermes took too long, so I stopped that request.")

    async def _abandon(self, did: str, say: str) -> None:
        self.deleg, self.draining = None, True
        self.drained.clear()
        try:
            await asyncio.wait_for(self.sess.interrupt(), 10)
        except Exception:
            log.warning("live delegation interrupt failed")
            self.draining = False
            self.lane_broken = True
        await self._append("commentary", did, say)
        if self.draining:
            try:
                await asyncio.wait_for(self.drained.wait(), self.cfg.drain_timeout)
            except asyncio.TimeoutError:
                self.lane_broken = True  # fail closed: the old turn never confirmed it stopped
                self.draining = False

    async def _backend_events(self) -> None:
        while True:
            ev = await self.sess.next_event()
            kind = ev.get("type")
            if kind == "closed":
                self.lane_broken = True
                if self.deleg is not None:
                    did, self.deleg = self.deleg["id"], None
                    await self._append("commentary", did, "Hermes disconnected before finishing that request.")
                return
            if kind == "complete" and self.draining:
                self.draining = False
                self.drained.set()
                continue
            if self.deleg is None or self.draining:
                continue  # not a turn this call owns
            did = self.deleg["id"]
            if kind == "delta":
                self.deleg["reply"] += ev.get("text", "")
            elif kind == "complete":
                final = (ev.get("text") or self.deleg["reply"] or "").strip()
                task = self.deleg.get("task")
                self.deleg = None
                if self.deleg_timer:
                    self.deleg_timer.cancel()
                await self.send(type="live_delegation", state="done")
                await self._append("commentary", did, final or "Hermes finished but had nothing to report.")
                if task and not self.closing:
                    self.spawn(self._refresh_context(task))
            elif kind == "approval":
                rid = ev.get("request_id", "")
                if not isinstance(rid, str):
                    continue
                choices = [c for c in ev.get("choices", []) if c in APPROVAL_CHOICES] or ["once", "deny"]
                if "deny" not in choices:
                    choices.append("deny")
                self.pending_approvals[rid] = choices
                await self.send(type="approval", request_id=rid, command=ev.get("command", ""),
                                description=ev.get("description", ""), choices=choices)
                await self._append("thinking", did, "Hermes is waiting for the user to approve an action on screen.")
            elif kind == "error":
                self.deleg = None
                if self.deleg_timer:
                    self.deleg_timer.cancel()
                await self._append("commentary", did, "Hermes reported an error and could not finish that request.")
            elif kind == "conflict":
                self.deleg, self.lane_broken = None, True
                await self._append("commentary", did, "Hermes is busy elsewhere, so I could not run that request.")

    # -- cleanup --------------------------------------------------------------------------------------------------
    async def _await_closed(self, pump) -> None:
        """After session.close was sent: wait for session.closed. With a running pump it observes it; otherwise (startup
        aborted / invalid before the pump existed) read the connection here so nobody waits on nobody."""
        t = self.cfg.live_close_timeout
        if pump is not None and not pump.done():
            await asyncio.wait_for(self.provider_done.wait(), t)
            return

        async def drain():
            while not self.provider_done.is_set():
                ev = await self.conn.recv()
                if ev is None:
                    self.provider_done.set()
                    self.final = self.final or "unconfirmed"  # transport ended without session.closed
                    return
                if ev.get("type") == "session.closed":
                    u = ev.get("usage")
                    if isinstance(u, dict) and isinstance(u.get("seconds"), (int, float)):
                        self.provider_usage = max(self.provider_usage, float(u["seconds"]))
                    self.final = "confirmed"
                    self.provider_done.set()
                    return
        await asyncio.wait_for(drain(), t)

    async def _cleanup(self, pump, extra) -> None:
        self.closing = True
        try:
            children = [t for t in (*extra, *self.tasks) if t is not None]
            for t in children:
                t.cancel()
            if children:
                _, stuck = await asyncio.wait(children, timeout=self.cfg.live_task_cancel_timeout)
                if stuck:  # never silent: a child that ignores cancellation is reported (and kept referenced by the loop)
                    log.warning("live cleanup: %d child task(s) did not stop in time", len(stuck))
            try:
                if self.sess is not None and self.deleg is not None and not self.draining:
                    await asyncio.wait_for(self.sess.interrupt(), 3)  # only a turn this call owns
            except Exception:
                log.warning("live interrupt on close failed")
            if self.conn is not None:
                try:
                    # session.close whenever session.start was sent (even if we never saw session.started or the call
                    # was aborted during startup), unless the provider already rejected the start or closed.
                    if self.start_sent and not self.start_rejected and not self.provider_done.is_set():
                        await asyncio.wait_for(self.conn.send({"type": "session.close", "event_id": self._eid("close")}), 5)
                        await self._await_closed(pump)
                except Exception:
                    self.final = self.final or "unconfirmed"  # finalization NOT confirmed (usage unknown)
                finally:
                    try:
                        await asyncio.wait_for(self.conn.close(), 5)  # upstream closed in finally, always
                    except Exception:
                        pass
            if pump is not None:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
            if self.started or (self.start_sent and not self.start_rejected):
                self.final = self.final or "unconfirmed"
                elapsed = (time.monotonic() - self.t0) if self.t0 else 0.0
                self._save_last()
                self.store.add_usage(max(elapsed, self.provider_usage))
                self.status.note_final(self.final)
        finally:
            try:
                await self._release_open()
            except Exception:
                log.exception("live backend open release failed")
            try:
                if self.sess is not None:
                    await asyncio.wait_for(self.sess.close(), self.cfg.live_backend_close_timeout)
            except Exception:
                log.exception("live backend close failed")  # incl. timeout: the wait is cancelled, the worker is SIGTERMed
            self.cleaned.set()
