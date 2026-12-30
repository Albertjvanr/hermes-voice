"""Backend abstraction plus the real gateway relay (subprocess-per-profile)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from .quick import QUICK_PROFILE

WORKER = Path(__file__).with_name("worker.py")


class BackendError(Exception):
    pass


class BackendSession:
    """One live conversation. Events are dicts: delta/complete/approval/notice/error/closed."""

    session_id: str | None = None
    async def next_event(self) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    async def transcribe(self, pcm16: bytes, sample_rate: int = 16000) -> str:  # pragma: no cover
        raise NotImplementedError

    async def submit(self, text: str, interrupted: bool = False, voice_context: str | None = None) -> None:  # pragma: no cover
        raise NotImplementedError

    async def interrupt(self) -> None:  # pragma: no cover
        raise NotImplementedError

    async def approve(self, request_id: str, choice: str) -> None:  # pragma: no cover
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover
        raise NotImplementedError


class Backend:
    async def list_profiles(self) -> list:  # pragma: no cover
        raise NotImplementedError

    async def list_sessions(self, profile: str) -> list:  # pragma: no cover
        raise NotImplementedError

    async def open(self, profile: str, session_id, quick: bool = False, live: bool = False,
                   on_created=None) -> BackendSession:  # pragma: no cover
        raise NotImplementedError

    async def live_context(self, query: str | None = None) -> dict:  # pragma: no cover
        """Read-only Hermes persona/memory context for a Live call (default profile only)."""
        raise NotImplementedError

    async def quick_memory(self, profile: str, request: dict) -> dict:  # pragma: no cover
        """One opt-in Quick memory job for one operator-approved profile."""
        raise NotImplementedError


def pcm16_to_wav(pcm: bytes, rate: int = 16000) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class WorkerProcess:
    """A worker bound to exactly one profile home."""

    def __init__(self, config, profile_home: Path | None):
        self.config, self.profile_home = config, profile_home
        self.proc: asyncio.subprocess.Process | None = None
        self.events: asyncio.Queue = asyncio.Queue()
        self._pending: dict = {}
        self._n = 0
        self._reader: asyncio.Task | None = None
        self.opened_id: str | None = None  # a NEW gateway session the worker announced before its open reply
        self.on_opened = None  # optional callback(session_id), called from the reader as soon as it is announced

    async def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "VOICE_HERMES_DEBUG")}
        env["VOICE_HERMES_REPO"] = str(self.config.repo)
        env["PYTHONPATH"] = str(self.config.repo)
        if self.profile_home is not None:
            env["HERMES_HOME"] = str(self.profile_home)
        self.proc = await asyncio.create_subprocess_exec(
            self.config.worker_python, "-I", str(WORKER), env=env, cwd=str(self.config.repo),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=4 * 1024 * 1024)
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "event" in msg:
                ev = msg["event"]
                if ev.get("type") == "opened":  # bookkeeping, not a conversation event
                    sid = ev.get("session_id")
                    if isinstance(sid, str) and sid:
                        self.opened_id = sid
                        if self.on_opened is not None:
                            try:
                                self.on_opened(sid)
                            except Exception:
                                pass
                elif ev.get("type") != "ready":
                    self.events.put_nowait(ev)
            elif msg.get("id") in self._pending:
                fut = self._pending.pop(msg["id"])
                if not fut.done():
                    fut.set_result(msg)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(BackendError("worker exited"))
        self.events.put_nowait({"type": "closed", "message": "worker exited"})

    async def call(self, cmd: str, timeout: float = 90.0, **params):
        assert self.proc and self.proc.stdin
        self._n += 1
        rid = self._n
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self.proc.stdin.write((json.dumps({"id": rid, "cmd": cmd, **params}) + "\n").encode())
            await self.proc.stdin.drain()
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if not msg.get("ok"):
            raise BackendError(msg.get("error", "worker error"))
        return msg["result"]

    async def stop(self) -> None:
        """Release the worker. Safe against cancellation: a cancel while waiting still terminates the process."""
        if not self.proc:
            return
        try:
            try:
                if self.proc.returncode is None:
                    self.proc.stdin.write(b'{"cmd":"quit"}\n')
                    await self.proc.stdin.drain()
                    await asyncio.wait_for(self.proc.wait(), 5)
            except (Exception, asyncio.CancelledError) as exc:
                if self.proc.returncode is None:
                    try:
                        self.proc.terminate()  # SIGTERM only: never a destructive kill of tool processes
                    except ProcessLookupError:
                        pass
                if isinstance(exc, asyncio.CancelledError):
                    raise
        finally:
            if self._reader:
                self._reader.cancel()


class GatewaySession(BackendSession):
    def __init__(self, worker: WorkerProcess, session_id, tmp_dir: Path):
        self.worker, self.session_id, self.tmp_dir = worker, session_id, tmp_dir

    async def next_event(self) -> dict:
        return await self.worker.events.get()

    async def transcribe(self, pcm16: bytes, sample_rate: int = 16000) -> str:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(suffix=".wav", dir=self.tmp_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(pcm16_to_wav(pcm16, sample_rate))
            return (await self.worker.call("stt", path=path, timeout=120))["text"]
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    async def submit(self, text: str, interrupted: bool = False, voice_context: str | None = None) -> None:
        extra = {"voice_context": voice_context} if voice_context else {}
        await self.worker.call("submit", text=text, interrupted=interrupted, activity=True, **extra)

    async def interrupt(self) -> None:
        await self.worker.call("interrupt", timeout=15)

    async def approve(self, request_id: str, choice: str) -> None:
        await self.worker.call("approve", request_id=request_id, choice=choice, timeout=15)

    async def close(self) -> None:
        # Ending a call detaches; it never deletes the stored conversation. Interrupting a running turn
        # is VoiceCall's decision (only a turn this call owns), not done here.
        await self.worker.stop()


class GatewayBackend(Backend):
    def __init__(self, config):
        self.config = config
        self._profiles_cache: tuple = (0.0, [])

    async def _profile_home(self, profile: str):
        names = await self._names()
        if profile not in names:
            raise BackendError("unknown profile")
        # Resolve the home inside a worker-less one-shot, from the profile name only.
        w = WorkerProcess(self.config, None)
        await w.start()
        try:
            res = await w.call("profile_home", name=profile, timeout=30)
        finally:
            await w.stop()
        return Path(res["home"])

    async def _names(self) -> list:
        ts, names = self._profiles_cache
        if time.monotonic() - ts < 15 and names:
            return names
        w = WorkerProcess(self.config, None)
        await w.start()
        try:
            names = (await w.call("profiles", timeout=60))["profiles"]
        finally:
            await w.stop()
        self._profiles_cache = (time.monotonic(), names)
        return names

    async def list_profiles(self) -> list:
        return [{"name": n, "label": n} for n in await self._names()]

    async def _worker_for(self, profile: str) -> WorkerProcess:
        home = await self._profile_home(profile)
        w = WorkerProcess(self.config, home)
        try:
            await w.start()
        except BaseException:  # incl. cancellation: a spawned worker must not outlive the failed/cancelled open
            await asyncio.shield(w.stop())
            raise
        return w

    async def list_sessions(self, profile: str) -> list:
        w = await self._worker_for(profile)
        try:
            return (await w.call("list_sessions", profile=profile, limit=50, timeout=60))["sessions"]
        finally:
            await w.stop()

    async def live_context(self, query: str | None = None) -> dict:
        # Parent-owned scratch also gets removed if the child crashes or must be terminated mid-read.
        # The worker's own finally handles normal paths; it is not the sole owner of plaintext snapshots.
        root = self.config.state_dir / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="live-context-", dir=root) as scratch:
            w = await self._worker_for(QUICK_PROFILE)  # the worker re-checks the real default home
            try:
                res = await w.call("live_context", query=query, scratch_dir=scratch, timeout=30)
            finally:
                await asyncio.shield(w.stop())
        return res if isinstance(res, dict) else {"sections": {}, "unavailable": ["persona", "memory", "user"]}

    async def quick_memory(self, profile: str, request: dict) -> dict:
        root = self.config.state_dir / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="quick-memory-", dir=root) as scratch:
            w = await self._worker_for(profile)  # HERMES_HOME is exactly this profile's; the worker re-checks it
            try:
                return await w.call("quick_memory", profile=profile, request=request, scratch_dir=scratch, timeout=30)
            finally:
                await asyncio.shield(w.stop())

    async def open(self, profile: str, session_id, quick: bool = False, live: bool = False,
                   on_created=None) -> BackendSession:
        if live:
            quick = True  # a Live delegation session is default-profile only, exactly like Quick (home checked by the worker)
        if quick and profile != QUICK_PROFILE:
            # Strict forcing, defence in depth: Quick Call only ever talks to the real default profile.
            raise BackendError("quick call is only available on the default profile")
        w = await self._worker_for(profile)
        w.on_opened = on_created  # set before the open command is sent, so the announcement cannot be missed
        try:
            res = await w.call("open", session_id=session_id, title="Voice Live" if live else "Voice", quick=bool(quick),
                               live=bool(live), timeout=90)
            return GatewaySession(w, res["session_id"], self.config.state_dir / "tmp")
        except BaseException:
            # Failure OR cancellation (the old `except Exception` let a cancelled open leak its worker process).
            await asyncio.shield(w.stop())
            raise
