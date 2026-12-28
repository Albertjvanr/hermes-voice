"""Legacy gateway mode and retired Quick session IDs. The default conversation mode uses talk.Room instead.

Quick Call is a separate, clearable conversation on the real default (Hermes) profile. It uses the gateway's ordinary
long-term-memory behaviour: nothing here changes, suppresses or promises anything about memory. Clear only forgets
the reference (the history and any memories stay).

The browser never sees or supplies these ids. The file is app-private (0600, state dir 0700), written atomically,
and a corrupt file fails closed to "no quick conversation" (the next Quick Call starts a fresh one). Retiring only
forgets the reference: nothing is ever deleted from the gateway.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

QUICK_PROFILE = "default"  # the real Hermes profile Quick Call always uses
QUICK_NAME = "Hermes"  # how that profile is shown to the owner
QUICK_LABEL = "Quick Call · " + QUICK_NAME

class QuickStore:
    """Retired ids are never evicted: every id that was ever quick must stay unreachable from normal mode."""

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "quick.json"
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            cur, retired = data.get("current"), data.get("retired", [])
            if (cur is not None and not isinstance(cur, str)) or not isinstance(retired, list):
                raise ValueError
            return {"current": cur, "retired": [r for r in retired if isinstance(r, str)]}
        except FileNotFoundError:
            return {"current": None, "retired": []}
        except (ValueError, OSError, AttributeError):
            return {"current": None, "retired": []}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".quick-")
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

    def current(self):
        with self._lock:
            return self._read()["current"]

    def set_current(self, sid: str) -> None:
        with self._lock:
            data = self._read()
            data["current"] = sid
            self._write(data)

    def retire(self, sid=None) -> None:
        """Forget `sid` (default: the current one) as the quick conversation and remember it as retired."""
        with self._lock:
            data = self._read()
            target = sid or data["current"]
            if target and target not in data["retired"]:
                data["retired"].append(target)
            if data["current"] == target or sid is None:
                data["current"] = None
            self._write(data)

    def is_quick(self, sid) -> bool:
        """True for the current AND every retired quick id: normal mode may never list or resume any of them."""
        if not isinstance(sid, str):
            return False
        with self._lock:
            data = self._read()
            return sid == data["current"] or sid in data["retired"]

    def hidden_ids(self) -> set:
        with self._lock:
            data = self._read()
            return set(data["retired"]) | ({data["current"]} if data["current"] else set())
