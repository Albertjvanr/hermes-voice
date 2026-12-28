"""Worker resume-busy and saved-listing tests. Turn ownership (admission_id contract) is in test_live_protocol.py.
The gateway client is a FIXTURE; nothing connects anywhere."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_stdout = sys.stdout
from voice_hermes import worker as W  # noqa: E402  (importing redirects sys.stdout to stderr)

sys.stdout = _stdout


class FakeClient:
    def __init__(self, receipt=None):
        self.events: asyncio.Queue = asyncio.Queue()
        self.calls: list = []
        self.receipt = receipt if receipt is not None else {"status": "streaming"}
        self.resume = {"session_id": "rt1", "stored_session_id": "st1"}

    async def rpc(self, method, **kw):
        self.calls.append((method, kw))
        if method == "prompt.submit":
            return self.receipt
        if method == "session.resume":
            return self.resume
        if method == "session.create":
            return {"session_id": "rt1", "stored_session_id": "st1"}
        return {}


def frame(kind, **payload):
    return {"method": "event", "params": {"type": kind, "session_id": "rt1", "payload": payload}}


class ResumeBusyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.w = W.Worker()
        self.client = FakeClient()

        async def connect():
            self.w.client = self.client
        self.w.connect = connect

        async def no_pump():
            await asyncio.sleep(3600)
        self.w.pump = no_pump
        self.addAsyncCleanup(self.cleanup)

    async def cleanup(self):
        if self.w._pump:
            self.w._pump.cancel()

    async def test_running_conversation_is_refused(self):
        for extra in ({"running": True}, {"status": "working"}, {"inflight": {"streaming": True}},
                      {"queued": {"x": 1}}, {"pending_approval": {"id": "p"}}):
            self.client.resume = {"session_id": "rt1", "stored_session_id": "st1", **extra}
            with self.assertRaises(RuntimeError) as cm:
                await self.w.handle({"cmd": "open", "session_id": "st1"})
            self.assertIn("busy on another surface", str(cm.exception))
            self.assertIsNone(self.w._pump)

    async def test_idle_conversation_is_joined(self):
        self.client.resume = {"session_id": "rt1", "stored_session_id": "st1", "running": False, "status": "idle"}
        res = await self.w.handle({"cmd": "open", "session_id": "st1"})
        self.assertEqual(res, {"session_id": "st1"})


class SavedListing(unittest.TestCase):
    """REVIEW_ITEMS 11: automated rows must never crowd human conversations out. Store and imports are FIXTURES."""

    def _run(self, rows, profile="alpha", home_ok=True, limit=50):
        import contextlib
        import dataclasses
        import types
        from unittest import mock

        @dataclasses.dataclass
        class Q:
            order: object = None
            exclude_sources: tuple = ()
            include_hidden: bool = False
            include_archived: bool = False
            include_subagents: bool = False

        class Entry:
            def __init__(self, r): self.r = r
            def as_list_row(self): return dict(self.r)

        class Repo:
            def list_sessions(self, q, window, compact_rows=False):  # applies the filters like the SQL does
                ok = [r for r in rows if r["source"] not in q.exclude_sources
                      and not (r.get("hidden") and not q.include_hidden) and not (r.get("archived") and not q.include_archived)]
                return [Entry(r) for r in ok[:window.limit]]

        @contextlib.contextmanager
        def opener(home):
            yield types.SimpleNamespace(sessions=Repo())

        mods = {
            "hermes_constants": types.SimpleNamespace(get_hermes_home=lambda: Path("/h/alpha")),
            "hermes_cli": types.ModuleType("hermes_cli"),
            "hermes_cli.profiles": types.SimpleNamespace(
                get_profile_dir=lambda n: Path("/h/alpha") if (n == "alpha" and home_ok) else Path("/h/" + n)),
            "persistence": types.ModuleType("persistence"),
            "persistence.conversation": types.ModuleType("persistence.conversation"),
            "persistence.conversation.sessions": types.SimpleNamespace(
                SessionQuery=Q, SessionWindow=lambda limit: types.SimpleNamespace(limit=limit),
                SessionOrder=types.SimpleNamespace(LAST_ACTIVE="la")),
        }
        with mock.patch.dict(sys.modules, mods):
            return W.list_saved_conversations(profile, limit, opener=opener)

    def test_automated_rows_do_not_crowd_out_human_sessions(self):
        auto = [{"id": "o%d" % i, "source": s, "last_active": 9000 - i}
                for i, s in zip(range(300), ["oneshot", "cron", "tool", "kanban", "subagent"] * 60)]
        human = [{"id": "h%d" % i, "source": "cli", "title": "T%d" % i, "message_count": 3, "last_active": 100 - i}
                 for i in range(5)]
        got = self._run(auto + human + [{"id": "hid", "source": "cli", "hidden": True}, {"id": "arc", "source": "cli", "archived": True},
                                        {"id": "other", "source": "cli", "profile_name": "beta"}])
        self.assertEqual([r["id"] for r in got], ["h0", "h1", "h2", "h3", "h4"])
        self.assertEqual(set(got[0]), {"id", "title", "preview", "started_at", "message_count", "source"})

    def test_bounded_to_fifty(self):
        rows = [{"id": "h%d" % i, "source": "telegram"} for i in range(400)]
        self.assertEqual(len(self._run(rows, limit=500)), 50)

    def test_profile_home_must_match(self):
        with self.assertRaises(ValueError):
            self._run([], profile="beta")


if __name__ == "__main__":
    unittest.main()
