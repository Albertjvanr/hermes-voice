"""Runtime configuration. Everything comes from the environment; no secrets live here."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REPO = Path.home() / ".hermes" / "hermes-agent"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8797
    state_dir: Path = Path.home() / ".local" / "share" / "hermes-voice"
    static_dir: Path = APP_DIR / "static"
    repo: Path = DEFAULT_REPO
    worker_python: str = sys.executable
    tts_voice: str = "en-US-JennyNeural"
    # Extra origins that may call the API / open the WebSocket (scheme://host[:port]).
    extra_origins: tuple = ()
    secure_cookie: bool = True
    session_ttl: float = 12 * 3600  # normal sign-in: absolute server-side expiry, browser-session cookie
    remember_ttl: float = 30 * 86400  # "Remember this device": absolute server-side expiry, persistent cookie
    max_sessions: int = 30  # unexpired sessions kept; oldest are revoked beyond this
    max_remembered: int = 8  # of which remembered ones; oldest remembered are revoked beyond this
    scrypt_n: int = 2 ** 17  # scrypt cost for NEW password hashes (stored per hash; tests lower it)
    setup_port: int = 8798  # loopback-only one-time owner setup server (NOT the reverse-proxied port)
    setup_timeout: float = 900.0  # setup server stops itself after 15 minutes
    heartbeat_timeout: float = 20.0
    resume_seconds: float = 30.0
    drain_timeout: float = 8.0  # how long a new turn waits for an interrupted one to confirm it stopped
    max_utterance_bytes: int = 16000 * 2 * 60  # 60 s of 16 kHz PCM16
    max_ws_message: int = 256 * 1024
    max_text_chars: int = 4000
    login_attempts: int = 5
    login_window: float = 300.0
    max_calls_per_identity: int = 2  # concurrent voice calls per signed-in session
    auth_check_interval: float = 5.0  # a live call re-validates its auth session this often
    api_rate: int = 120  # requests / minute / session
    # GPT-Live trial (QUICK only). Off by default; also fails closed without an operator validation record.
    live_trial: bool = False
    talk_only: bool = False
    talk_context: bool = True
    talk_effort: str = 'high'
    talk_prepare: bool = False
    talk_stream: bool = False
    quick_memory: Path | None = None  # operator's private policy file, outside the checkout; None = off
    live_model: str = "gpt-live-1.1"
    live_url: str = "wss://api.openai.com/v1/live/sessions"
    live_max_seconds: float = 600.0  # hard cap per Live call
    live_daily_seconds: float = 1800.0  # total Live time per UTC day, across every remembered owner session
    live_max_concurrent: int = 1  # Live calls at once, across all owner sessions/devices
    live_start_timeout: float = 15.0  # connect + session.started
    live_close_timeout: float = 15.0  # wait for session.closed after session.close
    live_open_release: float = 20.0  # cleanup waits this long for an in-flight Hermes session open to release it
    live_delegation_timeout: float = 180.0
    live_settle: float = 0.35  # lets the last transcript fragments of a request arrive before delegating
    live_result_chars: int = 1500  # total UTF-8 byte budget of one result, sent as appends of <=500 bytes (<=500 tokens)
    live_context_timeout: float = 10.0  # reading Hermes' persona/memory snapshot before the provider session starts
    live_backend_close_timeout: float = 10.0  # releasing the Hermes delegation worker at cleanup
    live_task_cancel_timeout: float = 5.0  # child tasks must stop within this at cleanup
    live_barge_interval: float = 2.0  # min seconds between barge-in notices to the voice model
    allowed_origins: tuple = field(init=False, default=())

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir)
        self.static_dir = Path(self.static_dir)
        base = [f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}", f"http://[::1]:{self.port}",
                f"https://127.0.0.1:{self.port}", f"https://localhost:{self.port}"]
        if not self.secure_cookie:
            for o in self.extra_origins:
                if (urlsplit(o).hostname or "") not in ("127.0.0.1", "localhost", "::1"):
                    raise ValueError("an insecure (non-Secure) cookie is only allowed for loopback origins, not " + o)
        self.allowed_origins = tuple(dict.fromkeys(base + [o.rstrip("/") for o in self.extra_origins]))

    @property
    def public_url(self):
        """First configured https origin (shown to the owner after setup); None when only loopback is configured."""
        for o in self.extra_origins:
            if o.lower().startswith("https://"):
                return o.rstrip("/")
        return None

    @property
    def db_path(self) -> Path:
        return self.state_dir / "auth.db"

    @property
    def allowed_hosts(self) -> frozenset:
        return frozenset(urlsplit(o).netloc.lower() for o in self.allowed_origins)

    @classmethod
    def from_env(cls) -> "Config":
        host = os.environ.get('VOICE_HERMES_HOST', '127.0.0.1')
        if host not in ('127.0.0.1', '::1', 'localhost'):
            raise ValueError('Use loopback behind a trusted HTTPS proxy')
        mode = os.environ.get('VOICE_HERMES_QUICK_ENGINE','conversation')
        if mode not in ('gateway','conversation'): raise ValueError('unknown Quick engine')
        memory = os.environ.get('VOICE_HERMES_QUICK_MEMORY','').strip()
        extra = tuple(o.strip() for o in os.environ.get("VOICE_HERMES_ALLOWED_ORIGINS", "").split(",") if o.strip())
        return cls(
            host=host,
            worker_python=os.environ.get('VOICE_HERMES_WORKER_PYTHON',sys.executable),
            tts_voice=os.environ.get('VOICE_HERMES_TTS_VOICE','en-US-JennyNeural'),
            talk_context=_env_bool('VOICE_HERMES_TALK_CONTEXT',False),
            port=int(os.environ.get("VOICE_HERMES_PORT", "8797")),
            state_dir=Path(os.environ.get("VOICE_HERMES_STATE", str(Path.home() / ".local" / "share" / "hermes-voice"))),
            repo=Path(os.environ.get("VOICE_HERMES_REPO", str(DEFAULT_REPO))),
            extra_origins=extra,
            talk_only=mode=='conversation',
            talk_prepare=mode=='conversation' and os.environ.get('VOICE_HERMES_TALK_PREPARE')=='1',
            talk_stream=mode=='conversation' and os.environ.get('VOICE_HERMES_TALK_STREAM')=='1',
            quick_memory=Path(memory) if memory else None,
            talk_effort=os.environ.get('VOICE_HERMES_QUICK_EFFORT','high'),
            # Browsers treat http://localhost and http://127.0.0.1 as secure contexts, but Safari drops
            # Secure cookies there; set VOICE_HERMES_INSECURE_COOKIE=1 for plain-http loopback only.
            secure_cookie=not _env_bool("VOICE_HERMES_INSECURE_COOKIE", False),
            live_trial=_env_bool("VOICE_HERMES_LIVE_TRIAL", False),
        )
