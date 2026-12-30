"""Per-profile worker, run as a subprocess under the Hermes repo venv.

Isolation model: one worker process per voice call (or per listing request), started with
``HERMES_HOME`` set to exactly one profile's home. The worker reaches the profile's own gateway owner
through the same-OS-user control socket (``hermes_cli.gateway_client.connect_gateway``), exactly like the
CLI and Desktop do: the app never holds a gateway token and never touches another profile's home.

Protocol: newline-delimited JSON on stdin/stdout. Requests ``{"id", "cmd", ...}`` get
``{"id", "ok": true, "result"}`` or ``{"id", "ok": false, "error"}``; asynchronous gateway activity is
``{"event": {...}}``. Library chatter on stdout is redirected to stderr so the channel stays clean.
"""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import sqlite3
import tempfile
import threading
import time
import json
import os
import sys
import types
import uuid
from pathlib import Path
from urllib.parse import quote

if __package__:
    from . import quick_memory_store
    from .voice_style import VOICE_STYLE
else:
    # Like talk_worker, the gateway worker starts under -I without the application path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import quick_memory_store
    from voice_style import VOICE_STYLE
    sys.path.pop(0)

_OUT = os.fdopen(os.dup(1), "w", buffering=1)
sys.stdout = sys.stderr  # anything a library prints must not corrupt the protocol channel


def _send(obj: dict) -> None:
    _OUT.write(json.dumps(obj, separators=(",", ":")) + "\n")
    _OUT.flush()


def _setup_path() -> None:
    repo = os.environ.get("VOICE_HERMES_REPO")
    if repo and repo not in sys.path:
        sys.path.insert(0, repo)


# Automated / internal sources are excluded IN the query, so they can never crowd human rows out of the window.
AUTOMATED_SOURCES = ("oneshot", "tool", "kanban", "cron", "subagent", "delegate", "unknown")
MAX_LISTED = 50


def _open_reader(home):
    from persistence_assembly import open_persistence_reader
    return open_persistence_reader(home)


def check_quick_home() -> None:
    """Quick Call is the real default profile only. Checked by the worker itself against ITS effective home, so a
    forged request (or a backend bug) cannot open a quick conversation inside another profile's home."""
    from hermes_constants import get_hermes_home
    from hermes_cli.profiles import get_profile_dir
    if get_profile_dir("default").resolve() != get_hermes_home().resolve():
        raise ValueError("quick call is only available on the default profile home")


def list_saved_conversations(profile: str, limit: int = 50, opener=None) -> list:
    """Most recent real saved conversations of ONE profile: id/title/count/source/last time only."""
    from hermes_constants import get_hermes_home
    from hermes_cli.profiles import get_profile_dir
    from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
    home = get_hermes_home().resolve()
    if get_profile_dir(profile).resolve() != home:  # strict: the worker's home must BE this profile's home
        raise ValueError("profile home mismatch")
    limit = max(1, min(int(limit), MAX_LISTED))
    query = SessionQuery(order=SessionOrder.LAST_ACTIVE, exclude_sources=AUTOMATED_SOURCES, include_hidden=False,
                         include_archived=False, include_subagents=False)
    with (opener or _open_reader)(home) as reader:
        entries = reader.sessions.list_sessions(query, SessionWindow(limit=limit * 2), compact_rows=True)
        rows = [e.as_list_row() for e in entries]
    out = []
    for r in rows:
        owner = (r.get("profile_name") or "").strip()
        if not r.get("id") or r.get("archived") or r.get("hidden"):
            continue
        if owner and owner != profile:
            continue
        if (r.get("source") or "").strip().lower() in AUTOMATED_SOURCES:
            continue
        out.append({"id": r["id"], "title": r.get("title") or "", "preview": "",
                    "started_at": r.get("last_active") or r.get("started_at") or 0,
                    "message_count": r.get("message_count") or 0, "source": r.get("source") or ""})
        if len(out) >= limit:
            break
    return out


LIVE_CONTEXT_SECTION_MAX = 12000  # per section, before the app bounds it again
LIVE_CONTEXT_SESSION = "voice-live-context"
VOICE_CONTEXT_LIMIT = 6000  # gateway/session_surface.py _VOICE_CONTEXT_LIMIT


def _default_loaders() -> dict:
    """The canonical, read-only library entry points. Imported lazily: only the worker venv has them."""
    def home():
        from hermes_constants import get_hermes_home
        return get_hermes_home()

    def config():
        from hermes_cli.config import load_config_readonly
        return load_config_readonly()

    def soul(h):
        from agent.prompt_builder import load_soul_md
        return load_soul_md(home_override=h)

    def builtin(cfg):
        from tools.memory_tool import MemoryStore, get_builtin_memory_config, get_builtin_memory_store_flags
        mem_on, user_on = get_builtin_memory_store_flags(cfg)
        if not (mem_on or user_on):
            return None, None
        mc = get_builtin_memory_config(cfg)
        store = MemoryStore(memory_char_limit=mc.get("memory_char_limit", 2200), user_char_limit=mc.get("user_char_limit", 1375),
                            memory_enabled=mem_on, user_profile_enabled=user_on)
        store.load_from_disk()  # creates an existing directory at most; never writes content
        return (store.format_for_system_prompt("memory") if mem_on else None,
                store.format_for_system_prompt("user") if user_on else None)

    def provider(name):
        from plugins.memory import load_memory_provider
        return load_memory_provider(name, register_skills=False)

    def redact(text):
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(text, force=True)
    return {"home": home, "config": config, "soul": soul, "builtin": builtin, "provider": provider, "redact": redact}


# ---- read-only provider snapshot seam ------------------------------------------------------------------------------
# HolographicStore._init_db() writes (WAL, schema, trigger fixes, chmod) even for agent_context="subagent", so the ORIGINAL
# store is never handed to the plugin. The original file is opened with SQLite `mode=ro`, copied with the online backup API
# into a private (0700 dir / 0600 file) scratch directory, and a fresh canonical provider instance is built on that copy via
# its public `config=` constructor argument. The scratch directory is removed in `finally` on every path.
SNAPSHOT_PARENT = None  # tests may override; production receives an app-owned per-worker scratch directory
SNAPSHOT_MAX_BYTES = 256 * 1024 * 1024
SNAPSHOT_TIMEOUT_S = 8.0
SUPPORTED_PROVIDER = "holographic"
_WAL_ALIAS_LOCK = threading.Lock()


@contextlib.contextmanager
def scoped_wal_alias(helper=None):
    """The installed holographic plugin still does `from hermes_state_wal import apply_wal_with_fallback`; the repo's canonical
    helper lives in `sqlite_support`. While the disposable snapshot is initialised, bind `sys.modules['hermes_state_wal']` to a
    tiny module exposing that SAME canonical function, and restore the previous binding afterwards (also on error). Nothing
    is copied or re-implemented; an existing real `hermes_state_wal` is left alone."""
    name = "hermes_state_wal"
    with _WAL_ALIAS_LOCK:
        prev = sys.modules.get(name)
        if prev is not None and hasattr(prev, "apply_wal_with_fallback"):
            yield
            return
        if helper is None:
            from sqlite_support import apply_wal_with_fallback as helper
        alias = types.ModuleType(name)
        alias.apply_wal_with_fallback = helper
        sys.modules[name] = alias
        try:
            yield
        finally:
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


def snapshot_sqlite(source: str, dest: str, *, max_bytes=None, timeout=None) -> None:
    """Bounded private copy of `source`, which is opened `mode=ro` (never created, never written)."""
    limit = SNAPSHOT_MAX_BYTES if max_bytes is None else max_bytes
    deadline = time.monotonic() + (SNAPSHOT_TIMEOUT_S if timeout is None else timeout)
    if os.stat(source).st_size > limit:
        raise ValueError("store too large for a snapshot")
    # The live gateway can open/write this store concurrently. Never claim immutable=1 merely because
    # a WAL sidecar is absent at one instant: that would disable SQLite's consistency/locking checks.
    # mode=ro forbids database writes; SQLite may maintain its normal transient lock sidecars.
    src = sqlite3.connect("file:%s?mode=ro" % quote(str(source)), uri=True, timeout=5.0)
    try:
        dst = sqlite3.connect(dest)
        try:
            def progress(status, remaining, total):
                if time.monotonic() > deadline:
                    raise TimeoutError("snapshot timed out")
            src.backup(dst, pages=256, progress=progress)
        finally:
            dst.close()
    finally:
        src.close()


@contextlib.contextmanager
def private_snapshot(source: str, *, parent=None, **kw):
    """Yields the path of a private snapshot of `source`; the directory (and any -wal/-shm) is always deleted."""
    parent = parent or SNAPSHOT_PARENT or (Path.home() / ".hermes" / "cache" / "scratch")
    Path(parent).mkdir(parents=True, exist_ok=True)
    d = tempfile.mkdtemp(prefix="voice-hermes-snap-", dir=parent)
    try:
        os.chmod(d, 0o700)
        dest = os.path.join(d, "snapshot.db")
        os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        snapshot_sqlite(source, dest, **kw)
        os.chmod(dest, 0o600)
        yield dest
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _read_holographic(prov, plugin_cfg: dict, home, query, ld, keep) -> None:
    """Raises on anything unsupported or unreadable: the caller reports `provider` unavailable (no detail)."""
    if type(prov).__name__ != "HolographicMemoryProvider" or getattr(prov, "name", None) != SUPPORTED_PROVIDER:
        raise RuntimeError("provider has no supported read-only reader")
    if str(plugin_cfg.get("scope", "profile")).strip().lower() != "profile":
        raise RuntimeError("only profile scope is read")
    if not prov.is_available():
        raise RuntimeError("provider not available")
    raw = plugin_cfg.get("db_path") or "$HERMES_HOME/memory_store.db"
    raw = str(raw).replace("${HERMES_HOME}", str(home)).replace("$HERMES_HOME", str(home))
    source = Path(raw).expanduser()
    if not source.is_file():
        raise RuntimeError("no store file")
    snap = ld.get("snapshot") or private_snapshot
    with snap(str(source)) as path:
        inst = None
        try:
            with ld.get("wal_alias", scoped_wal_alias)():
                inst = type(prov)(config={**plugin_cfg, "db_path": path, "scope": "profile"})
                inst.initialize(LIVE_CONTEXT_SESSION, hermes_home=str(home), agent_context="subagent", platform="voice-live")
                block = inst.system_prompt_block()
                if isinstance(block, str) and "Unavailable this session" in block:
                    raise RuntimeError("provider store cannot be opened")
                keep("provider", block)
                if isinstance(query, str) and query.strip():
                    keep("recall", inst.prefetch(query.strip()[:2000]))
        finally:
            if inst is not None:
                try:
                    with ld.get("wal_alias", scoped_wal_alias)():
                        inst.shutdown()
                except Exception:
                    pass


def read_live_context(query=None, *, check=None, loaders=None, scratch_dir=None) -> dict:
    """Read-only Hermes context for a Live call: SOUL, built-in memory (MEMORY.md / USER.md, honouring the enable flags)
    and, when `memory.provider` names one, that provider's own read-only mode (read through a private snapshot, never the original store) with `prefetch(query)` for facts relevant to the latest request.

    Returns {"sections": {name: redacted text}, "unavailable": [names]}. Sources that fail are named, never described: raw
    errors, config values and credentials are not returned. This is a context READER only; actual Hermes work, memory
    writes and approvals still go through the normal backend session."""
    (check or check_quick_home)()
    ld = {**_default_loaders(), **(loaders or {})}
    if scratch_dir is not None:
        ld["snapshot"] = lambda source: private_snapshot(source, parent=scratch_dir)
    sections: dict = {}
    unavailable: list = []

    def keep(name, text):
        if not isinstance(text, str) or not text.strip():
            return
        try:
            clean = ld["redact"](text.strip())  # a redactor that fails closes the section: nothing unredacted leaves
        except Exception:
            unavailable.append(name)
            return
        if isinstance(clean, str) and clean.strip():
            sections[name] = clean.strip()[:LIVE_CONTEXT_SECTION_MAX]

    home = cfg = None
    try:
        home, cfg = ld["home"](), ld["config"]()
        cfg = cfg if isinstance(cfg, dict) else {}
    except Exception:
        unavailable.extend(["persona", "memory", "user"])
    if home is not None:
        try:
            keep("persona", ld["soul"](home))
        except Exception:
            unavailable.append("persona")
        try:
            mem, user = ld["builtin"](cfg)
            keep("memory", mem)
            keep("user", user)
        except Exception:
            unavailable.extend(["memory", "user"])
        mem_cfg = cfg.get("memory") if isinstance(cfg.get("memory"), dict) else {}
        name = mem_cfg.get("provider")
        if isinstance(name, str) and name.strip():
            try:
                prov = ld["provider"](name.strip())
                if prov is None:
                    raise RuntimeError("provider not found")
                plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
                pcfg = plugins.get("hermes-memory-store") if isinstance(plugins.get("hermes-memory-store"), dict) else {}
                _read_holographic(prov, pcfg, home, query, ld, keep)
            except Exception:
                unavailable.append("provider")
    return {"sections": sections, "unavailable": list(dict.fromkeys(unavailable))}


# Exact tool names only. Never infer an operation from a preview, command or result.
_TOOL_ACTIVITY = {
    "web_search": "search", "public_search": "search", "web_extract": "web",
    "forecast": "weather", "weather": "weather", "calculate": "calculate", "exchange": "exchange",
    "read_file": "read", "search_files": "files", "skill_view": "guide", "session_search": "history",
    "write_file": "edit", "patch": "edit", "terminal": "command", "execute_code": "command",
    "process_manage": "process", "verify": "verify", "run_tests": "verify",
    "ha_get_state": "device", "ha_call_service": "device", "ha_list_entities": "device",
    "ha_list_services": "device",
}


class Worker:
    def __init__(self) -> None:
        self.client = None
        self.sid: str | None = None
        self._cm = None
        self._pump: asyncio.Task | None = None
        self._tasks: set = set()
        self.gen = None  # session generation from open (informational; never used to interrupt)
        self._prompts: dict = {}  # prompt_id -> execution_generation of OUR admission's approval request
        # Turn ownership (canonical contract: hermes_cli/gateway_agent.py, gateway/session_controls.py). Every
        # gateway event is stamped {type, session_id, execution_generation, admission_id?, payload}. Our
        # prompt.submit receipt carries the admission_id that identifies exactly OUR request, whether its status
        # is ``started`` or ``queued`` (behind other work). We bind to that admission_id and forward only frames
        # stamped with it. Other admissions' deltas / completes / approvals are ignored, never a conflict.
        self.awaiting_start = False   # submit sent, receipt not yet seen
        self.admission: str | None = None  # OUR admission (set from the receipt, cleared when it settles)
        self.admission_gen: int | None = None  # execution_generation stamped on OUR admission
        self.admission_status: str | None = None  # queued | started
        self._early: list = []  # session frames that raced ahead of the receipt, judged once it binds
        self._cancel_wanted = False  # interrupt asked before the receipt arrived
        self._started_sent = False
        self._active_tools: dict[str, str] = {}  # native tool id -> safe code, admission-local
        self.live = False  # this session is a GPT-Live delegation session (voice-live surface, no voice_turn)

    @property
    def turn_id(self):  # "do we own a turn": the bound admission
        return self.admission

    async def connect(self) -> None:
        # Attach only to an owner that is ALREADY running for this profile; never start or restart anything
        # merely because a phone opened the app (connect_gateway() without an endpoint would ensure/start one).
        from hermes_constants import get_hermes_home
        from hermes_cli.gateway_client import connect_gateway
        from hermes_cli.gateway_runtime import attachable, discover_gateway_endpoint, gateway_profile_home
        found = await asyncio.to_thread(discover_gateway_endpoint, gateway_profile_home(get_hermes_home()))
        if not attachable(found):
            raise RuntimeError("this profile's gateway is not running (%s); start it first" % (found.reason_code or found.state))
        self._cm = connect_gateway(endpoint=found.endpoint)
        self.client = await self._cm.__aenter__()
        try:  # declare that this client answers server->client requests (approvals)
            await self.client.rpc("client.capabilities", server_requests=True, client="voice-hermes")
        except Exception:
            pass

    async def disconnect(self) -> None:
        if self._pump:
            self._pump.cancel()
        if self._cm is not None:
            try:
                await self._cm.__aexit__(None, None, None)
            except Exception:
                pass
            self._cm = None

    async def pump(self) -> None:
        """Forward this session's gateway events and server requests as normalized events."""
        while True:
            frame = await self.client.events.get()
            if isinstance(frame, Exception):
                _send({"event": {"type": "closed", "message": str(frame)}})
                return
            method, params = frame.get("method"), frame.get("params") or {}
            if os.environ.get("VOICE_HERMES_DEBUG"):  # frame SHAPE only, never content
                _send({"event": {"type": "debug", "message": "%s %s sid_match=%s keys=%s" % (
                    method, params.get("type"), params.get("session_id") == self.sid, sorted(params)[:8]),
                    "payload_keys": sorted((params.get("payload") or {}).keys())[:20] if isinstance(params.get("payload"), dict) else []}})
            if method == "event":
                if params.get("session_id") != self.sid:
                    continue
                if self.awaiting_start and self.admission is None:
                    if len(self._early) < 500:
                        self._early.append(params)  # raced ahead of the receipt: judged once it binds
                    continue
                self.on_event(params)
            elif method == "approval" and "id" in frame:
                _send({"event": {"type": "approval", "request_id": str(params.get("request_id", "")),
                                 "command": str(params.get("command", ""))[:1000],
                                 "description": str(params.get("description", ""))[:500],
                                 "kind": params.get("kind"), "path": params.get("path"), "host": params.get("host"),
                                 "choices": [c for c in (params.get("choices") or ["once", "deny"]) if isinstance(c, str)]}})
            elif method and "id" in frame:  # clarify / sudo / secret ...: a voice client cannot answer safely
                await self.client.websocket.send(json.dumps({"jsonrpc": "2.0", "id": frame["id"], "error": {
                    "code": -32601, "message": "not supported by the voice client"}}))
                _send({"event": {"type": "notice", "message": "Hermes asked for input that voice cannot provide (%s); it was declined." % method}})

    def on_event(self, params: dict) -> None:
        """One gateway event for our session. Forwarded only if stamped with OUR admission_id."""
        payload = params.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        kind = params.get("type", "")
        admission = params.get("admission_id") or payload.get("admission_id")
        if self.admission is None or admission != self.admission:
            return  # no turn of ours, an unstamped frame, or another admission's frame: not ours
        gen = params.get("execution_generation")
        if kind in ("tool.start", "tool.complete"):
            # Only the gateway's execution stamp proves ownership, not tool-supplied payload fields.
            if (self.live or not self.sid or params.get("session_id") != self.sid
                    or params.get("admission_id") != self.admission or type(gen) is not int
                    or (self.admission_status == "started" and self.admission_gen not in (None, gen))):
                return
            self._tool_activity(kind, payload, gen)
            return
        if isinstance(gen, int):
            self.admission_gen = gen
        if kind == "message.start":
            self._mark_started()
        elif kind == "message.delta" and isinstance(payload.get("text"), str):
            self._mark_started()
            _send({"event": {"type": "delta", "text": payload["text"], "turn_id": self.admission}})
        elif kind == "message.complete":
            text = payload.get("text")
            _send({"event": {"type": "complete", "text": text if isinstance(text, str) else "",
                             "status": payload.get("status"), "turn_id": self.admission}})
            self._release()
        elif kind == "error":
            _send({"event": {"type": "error", "message": str(payload.get("message") or "error")[:300]}})
            self._release()
        elif kind == "approval.request":
            self._mark_started()
            pid = str(payload.get("prompt_id") or payload.get("request_id") or "")
            self._prompts[pid] = params.get("execution_generation", self.admission_gen)
            _send({"event": {"type": "approval", "request_id": pid,
                             "command": str(payload.get("command", ""))[:1000],
                             "description": str(payload.get("description", ""))[:500],
                             "kind": payload.get("kind"), "path": payload.get("path"), "host": payload.get("host"),
                             "choices": [c for c in (payload.get("choices") or ["once", "deny"]) if isinstance(c, str)]}})

    def _tool_activity(self, kind: str, payload: dict, gen: int) -> None:
        tool_id = payload.get("tool_id") or payload.get("tool_call_id") or ""
        if not isinstance(tool_id, str):
            return
        if kind == "tool.start":
            if tool_id in self._active_tools:
                return
            self.admission_gen = gen
            self._mark_started()
            name = payload.get("name") or payload.get("tool_name")
            code = _TOOL_ACTIVITY.get(name, "working") if isinstance(name, str) else "working"
            self._active_tools[tool_id] = code
        else:
            previous = self._active_tools.pop(tool_id, None)
            if previous is None:
                return
            if self._active_tools:
                code = next(reversed(self._active_tools.values()))
                if code != previous:
                    _send({"event": {"type": "activity", "code": code, "turn_id": self.admission}})
                return
            failed = payload.get("is_error") is True and previous in ("search", "weather", "exchange", "calculate")
            code = "lookup_failed" if failed else "thinking"
        _send({"event": {"type": "activity", "code": code, "turn_id": self.admission}})

    def _mark_started(self) -> None:
        self.admission_status = "started"
        if not self._started_sent:
            self._started_sent = True
            _send({"event": {"type": "start", "turn_id": self.admission}})

    def _release(self) -> None:
        self._active_tools.clear()
        self.admission = self.admission_gen = self.admission_status = None
        self.awaiting_start = self._cancel_wanted = self._started_sent = False
        self._early.clear()

    def _bind(self, receipt) -> bool:
        """Bind OUR admission from the prompt.submit receipt. False (and a conflict) if none can be proven."""
        status = receipt.get("status") if isinstance(receipt, dict) else None
        adm = receipt.get("admission_id") if isinstance(receipt, dict) else None
        if status not in ("queued", "started") or not isinstance(adm, str) or not adm:
            self._conflict("the gateway did not admit this prompt as its own turn (%s)" % (status or "no status"))
            return False
        self.admission, self.admission_status = adm, status
        gen = receipt.get("execution_generation")
        self.admission_gen = gen if isinstance(gen, int) else None
        early, self._early = self._early, []
        for params in early:  # frames that beat the receipt back
            self.on_event(params)
        return True

    def _conflict(self, why: str) -> None:
        self._release()
        _send({"event": {"type": "conflict", "message": why}})

    async def _cancel_own(self) -> None:
        """Stop only OUR admission: a queued one is withdrawn by exact id; a started one is interrupted at its own
        generation. Never a bare session interrupt."""
        if self.admission_status == "started" and self.admission_gen is not None:
            await self.client.rpc("session.interrupt", session_id=self.sid, execution_generation=self.admission_gen)
        else:
            await self.client.rpc("prompt.cancel", session_id=self.sid, admission_id=self.admission)

    @staticmethod
    def busy_reason(res: dict) -> str | None:
        """Why a resumed conversation must not be joined (another surface may be driving it), else None."""
        if res.get("running"):
            return "a turn is running"
        if res.get("status") not in (None, "idle"):
            return "its status is %s" % res.get("status")
        if res.get("inflight") or res.get("queued") or res.get("pending_approval") or res.get("open_requests"):
            return "it has in-flight work"
        return None

    async def handle(self, req: dict):
        cmd = req["cmd"]
        if cmd == "list_sessions":
            # Read-only listing straight from this profile's own store: no gateway, no transcript reads.
            return {"sessions": await asyncio.to_thread(list_saved_conversations, str(req.get("profile") or ""),
                                                        int(req.get("limit", 50)))}
        if cmd == "open":
            if req.get("quick"):
                check_quick_home()  # before any gateway contact
            await self.connect()
            # Live owns a hidden resumable conversation. Let the gateway itself close its runtime
            # on transport loss, including a create whose reply never reaches this worker.
            # The persisted history is retained; Normal/standard Quick params remain unchanged.
            lifecycle = {"close_on_disconnect": True} if req.get("live") else {}
            if req.get("session_id"):
                res = await self.client.rpc("session.resume", session_id=req["session_id"], omit_messages=True,
                                            _timeout=60, **lifecycle)
                why = self.busy_reason(res)
                if why:  # fail closed: never attach a call to a conversation another surface is driving
                    raise RuntimeError("this conversation is busy on another surface (%s); try again when it is idle" % why)
            else:
                create = {**lifecycle, "hidden": True} if req.get("live") else {}
                res = await self.client.rpc("session.create", source="gui", **create)
            self.sid = res["session_id"]
            self.gen = res.get("execution_generation")
            self.live = bool(req.get("live"))
            self._pump = asyncio.create_task(self.pump())
            stored = res.get("stored_session_id") or self.sid
            if not req.get("session_id"):
                # A NEW gateway session now exists. Announce its id BEFORE the open reply, so a caller that is cancelled or
                # times out before the reply lands can still retire it instead of leaving an unowned session behind.
                _send({"event": {"type": "opened", "session_id": stored}})
            return {"session_id": stored}
        if cmd == "submit":
            if self.admission is not None or self.awaiting_start:
                raise RuntimeError("a turn is already in progress")
            self._early.clear()
            self.awaiting_start = True  # set BEFORE the rpc: events can arrive before the receipt

            t_submit = time.monotonic()
            if self.live:
                # Supported per-turn surface (gateway/session_surface.py). NOT voice_turn: that switches the auxiliary route.
                ctx = req.get("voice_context")
                surface = {"surface": "voice-live"}
                if isinstance(ctx, str) and ctx.strip():
                    surface["voice_context"] = ctx.strip()[:VOICE_CONTEXT_LIMIT]
            else:
                # Model-only style note: keep the original transcript in saved topics.
                surface = {"voice_turn": True,
                           "api_text": f"[Voice style: {VOICE_STYLE}]\n" + req["text"]}

            async def run():
                try:
                    receipt = await self.client.rpc(
                        "prompt.submit", session_id=self.sid, submission_id=uuid.uuid4().hex, text=req["text"],
                        **surface, **({"interrupted": True} if req.get("interrupted") else {}), _timeout=30)
                    # queued and started both carry OUR admission_id; voice_stopped / no admission: nothing owned.
                    bound = self._bind(receipt)
                    if bound:  # emitted AFTER binding; numeric only, no ids or text
                        if not self.live and req.get('activity') is True and self.admission_status == 'queued':
                            _send({'event': {'type':'activity','code':'queued','turn_id':self.admission}})
                        _send({"event": {"type": "admitted", "elapsed_ms": round((time.monotonic() - t_submit) * 1000)}})
                    if bound and self._cancel_wanted:
                        self._cancel_wanted = False
                        await self._cancel_own()
                except Exception as exc:  # reported, never swallowed
                    self._release()
                    _send({"event": {"type": "error", "message": str(exc)[:300]}})
            t = asyncio.create_task(run())
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
            return {}
        if cmd == "interrupt":
            if self.admission is None and not self.awaiting_start:
                return {"skipped": True}  # never interrupt a turn this call does not own
            if self.admission is None:  # submit in flight: cancel exactly that admission once it is known
                self._cancel_wanted = True
                return {"pending": True}
            await self._cancel_own()
            return {}
        if cmd == "approve":
            choice = req.get("choice")
            if choice not in ("once", "session", "always", "deny"):
                raise ValueError("bad choice")
            pid = req["request_id"]
            if pid not in self._prompts:
                raise ValueError("unknown approval prompt")
            await self.client.rpc("approval.respond", session_id=self.sid, execution_generation=self._prompts.pop(pid),
                                  prompt_id=pid, choice=choice)
            return {}
        if cmd == "live_context":
            # Strictly the real default home (checked inside), read-only, no gateway contact.
            return await asyncio.to_thread(read_live_context, req.get("query") if isinstance(req.get("query"), str) else None,
                                           scratch_dir=req.get("scratch_dir"))
        if cmd == "quick_memory":
            # Opt-in and operator-approved per profile. No gateway contact; every proof is re-checked against THIS home.
            scratch = req.get("scratch_dir")
            if not isinstance(scratch, str) or not scratch:
                raise ValueError("private scratch directory required")
            return await asyncio.to_thread(
                quick_memory_store.run, req.get("profile"), req.get("request"), wal_alias=scoped_wal_alias,
                snapshot=lambda source: private_snapshot(source, parent=scratch))
        if cmd == "stt":
            from tools.transcription_tools import transcribe_audio
            res = await asyncio.to_thread(transcribe_audio, req["path"], None, "voice_mode")
            if not res.get("success"):
                raise RuntimeError(str(res.get("error") or "transcription failed")[:200])
            return {"text": res.get("transcript", "")}
        if cmd == "profile_home":
            from hermes_cli.profiles import get_profile_dir, list_profile_names
            name = str(req["name"])
            if name != "default" and name not in list_profile_names():
                raise ValueError("unknown profile")
            return {"home": str(get_profile_dir(name))}
        if cmd == "profiles":
            from hermes_cli.profiles import get_profile_dir, list_profile_names
            names = list(list_profile_names())
            if "default" not in names:
                names.insert(0, "default")
            return {"profiles": [n for n in names if get_profile_dir(n).is_dir()]}
        raise ValueError("unknown cmd")


async def main() -> None:
    _setup_path()
    worker = Worker()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    _send({"event": {"type": "ready"}})
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            result = await worker.handle(req)
            _send({"id": req.get("id"), "ok": True, "result": result})
        except Exception as exc:
            rid = req.get("id") if isinstance(locals().get("req"), dict) else None
            _send({"id": rid, "ok": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])})
    await worker.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
