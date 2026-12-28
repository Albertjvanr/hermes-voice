"""Quick Call backend tests. All backends are FIXTURES (tests/fakes.py): they prove the app's own enforcement
(forced profile, own conversation, retirement, race handling), NOT the live gateway."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_server import Base  # noqa: E402

from voice_hermes import worker  # noqa: E402
from voice_hermes.backend import BackendError  # noqa: E402
from voice_hermes.quick import QuickStore  # noqa: E402


class QuickBase(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend.data["default"] = [{"id": "sess-d1", "title": "Default chat"}]
        self.csrf = await self.login()

    async def quick(self, **extra):
        ws = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        await ws.send_json({"type": "hello", "csrf": self.csrf, "mode": "quick", **extra})
        self.addAsyncCleanup(ws.close)
        return ws

    async def clear(self, csrf=None):
        return await self.http.post(self.base + "/api/quick/clear", json={},
                                    headers={"Origin": self.base, "X-CSRF-Token": csrf or self.csrf})

    async def until(self, pred, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while not pred():
            if asyncio.get_running_loop().time() > end:
                self.fail("condition not reached")
            await asyncio.sleep(0.01)

    async def ready(self, ws):
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "ready")
        return data


class QuickBackendTests(QuickBase):
    async def test_quick_forces_default_profile_and_ignores_selectors(self):
        ws = await self.quick(profile="alpha", session_id="sess-a1", agent="beta", topic="sess-b1")
        ready = await self.ready(ws)
        self.assertEqual(self.backend.quick_opened, [("default", None)])
        self.assertEqual(self.backend.opened, [])
        self.assertEqual(ready["mode"], "quick")
        self.assertNotIn("session_id", ready)  # the id is never sent to the browser
        self.assertEqual(ready["label"], "Quick Call · Hermes")
        self.assertTrue(self.backend.sessions[0].quick)

    async def test_foreign_ids_never_reach_the_gateway_in_quick_mode(self):
        for foreign in ("sess-a1", "sess-b1", "sess-d1", "../etc", "x" * 400, 7, {"a": 1}):
            ws = await self.quick(session_id=foreign)
            await self.ready(ws)
            await ws.close()
        self.assertTrue(all(sid in (None, "quick-1") for _, sid in self.backend.quick_opened), self.backend.quick_opened)

    async def test_unknown_mode_is_refused(self):
        ws = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        await ws.send_json({"type": "hello", "csrf": self.csrf, "mode": "turbo", "profile": "alpha"})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("mode", data["message"])
        self.assertEqual(self.backend.opened + self.backend.quick_opened, [])

    async def test_quick_conversation_survives_end_and_start_and_is_reused(self):
        ws = await self.quick()
        await self.ready(ws)
        self.assertEqual(self.backend.sessions[0].session_id, "quick-1")
        await ws.send_json({"type": "end"})
        await self.until(lambda: self.backend.sessions[0].closed)
        ws2 = await self.quick()
        await self.ready(ws2)
        self.assertEqual(self.backend.quick_opened, [("default", None), ("default", "quick-1")])
        self.assertFalse(any(s.deleted for s in self.backend.sessions))

    async def test_quick_session_id_survives_app_restart(self):
        ws = await self.quick()
        await self.ready(ws)
        store = QuickStore(self.cfg.state_dir)  # a new process reading the same state directory
        self.assertEqual(store.current(), "quick-1")

    async def test_clear_retires_actual_session_and_next_call_is_fresh(self):
        ws = await self.quick()
        await self.ready(ws)
        r = await self.clear()
        self.assertEqual(r.status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "quick_cleared")
        s1 = self.backend.sessions[0]
        self.assertTrue(s1.closed)
        self.assertFalse(s1.deleted)  # history is never deleted
        ws2 = await self.quick()
        await self.ready(ws2)
        self.assertEqual(self.backend.sessions[-1].session_id, "quick-2")
        self.assertEqual(self.backend.quick_opened[-1], ("default", None))

    async def test_retired_id_cannot_be_resumed_by_normal_mode_or_listed(self):
        ws = await self.quick()
        await self.ready(ws)
        await self.clear()
        self.backend.data["default"].append({"id": "quick-1", "title": "Voice"})
        listed = await (await self.http.get(self.base + "/api/profiles/default/sessions")).json()
        self.assertEqual([s["id"] for s in listed["sessions"]], ["sess-d1"])
        n = await self.connect(self.csrf, profile="default", session_id="quick-1")
        data, _ = await self.recv_until(n, lambda m: m["type"] == "error")
        self.assertIn("unknown conversation", data["message"])

    async def test_active_quick_session_hidden_from_normal_topics_and_unresumable(self):
        ws = await self.quick()
        await self.ready(ws)
        self.backend.data["default"].append({"id": "quick-1", "title": "Voice"})
        listed = await (await self.http.get(self.base + "/api/profiles/default/sessions")).json()
        self.assertNotIn("quick-1", [s["id"] for s in listed["sessions"]])
        n = await self.connect(self.csrf, profile="default", session_id="quick-1")
        await self.recv_until(n, lambda m: m["type"] == "error")
        self.assertEqual(self.backend.opened, [])

    async def test_normal_mode_unaffected_and_independent(self):
        n = await self.connect(self.csrf, profile="alpha", session_id="sess-a1")
        ready = await self.recv_until(n, lambda m: m["type"] == "ready")
        self.assertNotEqual(ready[0].get("mode"), "quick")
        q = await self.quick()
        await self.ready(q)
        self.assertEqual(self.backend.opened, [("alpha", "sess-a1")])
        self.assertFalse(self.backend.sessions[0].quick)
        await self.clear()  # clearing quick never touches the normal call
        await self.recv_until(q, lambda m: m["type"] == "closed")
        self.assertFalse(self.backend.sessions[0].closed)

    async def test_default_is_displayed_as_hermes_but_kept_internally(self):
        self.backend.data["default"] = []
        profiles = (await (await self.http.get(self.base + "/api/profiles")).json())["profiles"]
        default = [p for p in profiles if p["name"] == "default"][0]
        self.assertEqual(default["label"], "Hermes")
        info = await (await self.http.get(self.base + "/api/quick")).json()
        self.assertEqual(info["label"], "Quick Call · Hermes")
        self.assertFalse(info["has_conversation"])
        self.assertNotIn("session", json.dumps(info).replace("has_conversation", ""))  # no ids are exposed

    async def test_clear_requires_csrf_and_origin(self):
        self.assertEqual((await self.clear(csrf="wrong")).status, 403)
        r = await self.http.post(self.base + "/api/quick/clear", json={}, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status, 403)
        fresh = await self.http.post(self.base + "/api/logout", json={}, headers={"Origin": self.base, "X-CSRF-Token": self.csrf})
        self.assertEqual(fresh.status, 200)
        self.assertEqual((await self.clear()).status, 401)

    async def test_new_quick_start_supersedes_old_call_only_after_old_one_released(self):
        a = await self.quick()
        await self.ready(a)
        b = await self.quick()
        await self.ready(b)
        data, _ = await self.recv_until(a, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "superseded")
        self.assertTrue(self.backend.sessions[0].closed)  # old worker released before the new one opened
        self.assertEqual(self.backend.quick_opened, [("default", None), ("default", "quick-1")])

    async def test_clear_during_open_discards_the_new_session(self):
        self.backend.open_gate = asyncio.Event()
        ws = await self.quick()
        for _ in range(100):
            if self.backend.quick_opened:
                break
            await asyncio.sleep(0.01)
        self.assertEqual((await self.clear()).status, 200)
        self.backend.open_gate.set()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "quick_cleared")
        self.assertTrue(self.backend.sessions[0].closed)
        ws2 = await self.quick()
        await self.ready(ws2)
        self.assertEqual(self.backend.sessions[-1].session_id, "quick-2")  # the half-opened id was retired

    async def test_stale_events_from_before_clear_never_reach_next_quick_call(self):
        ws = await self.quick()
        await self.ready(ws)
        old = self.backend.sessions[0]
        await self.clear()
        await self.recv_until(ws, lambda m: m["type"] == "closed")
        ws2 = await self.quick()
        await self.ready(ws2)
        await old.events.put({"type": "delta", "text": "STALE ", "turn_id": "t"})
        await old.events.put({"type": "complete", "text": "STALE REPLY", "turn_id": "t"})
        await asyncio.sleep(0.2)
        self.assertEqual(self.tts.spoken, [])
        await ws2.send_json({"type": "end"})

    async def test_clear_while_thinking_interrupts_only_its_own_turn_and_stops_speech(self):
        ws = await self.quick()
        await self.ready(ws)
        sess = self.backend.sessions[0]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m["type"] == "state" and m["state"] == "thinking")
        await self.clear()
        await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertTrue(sess.closed)
        self.assertEqual(sess.interrupts, 1)
        await sess.events.put({"type": "complete", "text": "late reply after clear", "turn_id": "x"})
        await asyncio.sleep(0.2)
        self.assertEqual(self.tts.spoken, [])

    async def test_clear_while_speaking_ends_playback_path(self):
        ws = await self.quick()
        await self.ready(ws)
        sess = self.backend.sessions[0]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m["type"] == "state" and m["state"] == "thinking")
        sess.events.put_nowait({"type": "delta", "text": "Good morning. How can I help you today? "})
        await self.recv_until(ws, lambda m: m["type"] == "tts")
        await self.clear()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "quick_cleared")
        self.assertTrue(sess.closed)

    async def test_signout_closes_quick_call(self):
        ws = await self.quick()
        await self.ready(ws)
        await self.http.post(self.base + "/api/logout", json={}, headers={"Origin": self.base, "X-CSRF-Token": self.csrf})
        await self.recv_until(ws, lambda m: m["type"] == "closed")
        await self.until(lambda: self.backend.sessions[0].closed)

    async def test_failed_open_leaves_no_reference(self):
        self.backend.quick_open_error = "gateway down"
        ws = await self.quick()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("Quick Call", data["message"])
        self.assertNotIn("gateway down", data["message"])  # backend detail is not leaked
        self.assertIsNone(QuickStore(self.cfg.state_dir).current())


class QuickOverlapTests(QuickBase):
    async def test_start_during_clear_waits_and_gets_a_fresh_conversation_not_the_retired_one(self):
        a = await self.quick()
        await self.ready(a)  # current = quick-1, live
        gate = asyncio.Event()
        orig = self.backend.sessions[0].close

        async def slow_close():
            await gate.wait()
            await orig()
        self.backend.sessions[0].close = slow_close  # the old worker releases slowly, widening the window
        clear_task = asyncio.ensure_future(self.clear())
        await asyncio.sleep(0.1)
        b = await self.quick()  # starts while the clear is still waiting for the old call to release
        await asyncio.sleep(0.2)
        self.assertEqual(self.backend.quick_opened, [("default", None)])  # not opened (let alone resumed) yet
        gate.set()
        self.assertEqual((await clear_task).status, 200)
        await self.ready(b)
        self.assertEqual(self.backend.quick_opened[-1], ("default", None))  # fresh: never quick-1 again
        self.assertEqual(self.backend.sessions[-1].session_id, "quick-2")
        self.assertEqual(QuickStore(self.cfg.state_dir).current(), "quick-2")  # clear did not wipe the newer current
        self.assertTrue(QuickStore(self.cfg.state_dir).is_quick("quick-1"))

    async def test_overlapping_clears_retire_each_conversation_once_and_keep_newer_current(self):
        a = await self.quick()
        await self.ready(a)
        r1, r2 = await asyncio.gather(self.clear(), self.clear())
        self.assertEqual({r1.status, r2.status}, {200})
        self.assertEqual(sorted([(await r1.json())["cleared"], (await r2.json())["cleared"]]), [False, True])
        b = await self.quick()
        await self.ready(b)
        self.assertEqual(QuickStore(self.cfg.state_dir).current(), "quick-2")
        self.assertEqual((await self.clear()).status, 200)
        self.assertIsNone(QuickStore(self.cfg.state_dir).current())
        self.assertEqual(sorted(QuickStore(self.cfg.state_dir).hidden_ids()), ["quick-1", "quick-2"])

    async def test_start_queued_before_a_clear_is_stale_and_never_becomes_current(self):
        self.backend.open_gate = asyncio.Event()
        ws = await self.quick()
        await self.until(lambda: self.backend.quick_opened)
        clear_task = asyncio.ensure_future(self.clear())
        await asyncio.sleep(0.1)
        self.backend.open_gate.set()
        self.assertEqual((await clear_task).status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "quick_cleared")
        self.assertNotIn(QuickStore(self.cfg.state_dir).current(), ("quick-1",))
        self.assertTrue(QuickStore(self.cfg.state_dir).is_quick("quick-1"))  # created by the stale start: retired
        self.assertTrue(self.backend.sessions[0].closed)


class QuickOrdinaryBehaviourTests(QuickBase):
    """Quick Call is an ordinary conversation: no refusal layer, no memory-policy claim, no extra gateway state."""

    async def test_api_has_no_availability_gate_or_memory_claim(self):
        info = await (await self.http.get(self.base + "/api/quick")).json()
        self.assertNotIn("available", info)
        self.assertNotIn("unavailable_reason", info)
        self.assertEqual(set(info), {"label", "name", "has_conversation"})

    async def test_quick_starts_without_any_policy_confirmation(self):
        ws = await self.quick()
        data = await self.ready(ws)
        self.assertEqual(data["mode"], "quick")
        self.assertFalse(hasattr(self.backend.sessions[0], "memory_writes_blocked"))
        self.assertIsNone(self.backend.quick_open_error)

    async def test_busy_error_is_reported_without_backend_detail(self):
        self.backend.quick_open_error = "this conversation is busy on another surface (a turn is running)"
        ws = await self.quick()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("busy", data["message"])
        self.assertNotIn("turn is running", data["message"])

    async def test_new_resume_clear_new_gives_distinct_actual_ids_in_order(self):
        seen = []
        for step in ("new", "resume", "clear", "new", "resume"):
            if step == "clear":
                self.assertEqual((await self.clear()).status, 200)
                continue
            ws = await self.quick()
            await self.ready(ws)
            seen.append(self.backend.sessions[-1].session_id)
            await ws.send_json({"type": "end"})
            await self.until(lambda: self.backend.sessions[-1].closed)
        self.assertEqual(seen, ["quick-1", "quick-1", "quick-2", "quick-2"])
        self.assertEqual(QuickStore(self.cfg.state_dir).current(), "quick-2")
        self.assertTrue(QuickStore(self.cfg.state_dir).is_quick("quick-1"))

    async def test_clear_with_no_conversation_is_harmless(self):
        r = await self.clear()
        self.assertEqual(await r.json(), {"ok": True, "cleared": False})
        self.assertEqual(self.backend.sessions, [])

    async def test_clear_twice_does_not_retire_a_new_conversation(self):
        ws = await self.quick()
        await self.ready(ws)
        await self.clear()
        await self.clear()
        self.assertIsNone(QuickStore(self.cfg.state_dir).current())
        ws2 = await self.quick()
        await self.ready(ws2)
        self.assertEqual(self.backend.sessions[-1].session_id, "quick-2")

    async def test_quick_requires_auth_and_origin_and_csrf(self):
        import aiohttp
        async with aiohttp.ClientSession() as anon:  # no cookie: not signed in
            with self.assertRaises(aiohttp.WSServerHandshakeError):
                await anon.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        for hello in ({"type": "hello", "csrf": "wrong", "mode": "quick"}, {"type": "hello", "mode": "quick"}):
            ws = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
            await ws.send_json(hello)
            data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
            self.assertIn("csrf", data["message"])
        import aiohttp
        with self.assertRaises(aiohttp.WSServerHandshakeError):
            await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": "https://evil.example"})
        self.assertEqual(self.backend.quick_opened, [])

    async def test_quick_ids_are_owner_bound_and_never_taken_from_the_browser(self):
        ws = await self.quick(session_id="quick-99", quick_session="quick-99", conversation="quick-99")
        await self.ready(ws)
        self.assertEqual(self.backend.quick_opened, [("default", None)])
        await ws.send_json({"type": "end"})
        ws2 = await self.quick(session_id="sess-b1")
        await self.ready(ws2)
        self.assertEqual(self.backend.quick_opened[-1], ("default", "quick-1"))

    async def test_normal_cannot_resume_current_or_retired_quick_ids_and_normal_ids_are_not_quick(self):
        ws = await self.quick()
        await self.ready(ws)
        await self.clear()
        ws = await self.quick()
        await self.ready(ws)
        for sid in ("quick-1", "quick-2"):
            self.backend.data["default"].append({"id": sid, "title": "Voice"})
            n = await self.connect(self.csrf, profile="default", session_id=sid)
            data, _ = await self.recv_until(n, lambda m: m["type"] == "error")
            self.assertIn("unknown conversation", data["message"])
        self.assertEqual(self.backend.opened, [])
        n = await self.connect(self.csrf, profile="default", session_id="sess-d1")  # a normal Hermes topic still works
        await self.recv_until(n, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.opened, [("default", "sess-d1")])
        self.assertFalse(QuickStore(self.cfg.state_dir).is_quick("sess-d1"))

    async def test_normal_selected_agent_and_topic_unchanged_by_quick(self):
        n = await self.connect(self.csrf, profile="beta", session_id="sess-b1")
        await self.recv_until(n, lambda m: m["type"] == "ready")
        await n.send_json({"type": "end"})
        await self.until(lambda: self.backend.sessions[0].closed)
        q = await self.quick()
        await self.ready(q)
        await self.clear()
        n2 = await self.connect(self.csrf, profile="beta", session_id="sess-b1")
        await self.recv_until(n2, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.opened, [("beta", "sess-b1"), ("beta", "sess-b1")])

    async def test_quick_transcripts_do_not_cross_into_normal_call(self):
        q = await self.quick()
        await self.ready(q)
        await self.speak(q)
        await self.recv_until(q, lambda m: m["type"] == "state" and m["state"] == "thinking")
        self.assertEqual(self.backend.sessions[0].submits[0][0], "hello there")
        n = await self.connect(self.csrf, profile="alpha")
        await self.recv_until(n, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.sessions[1].submits, [])


class QuickStoreTests(unittest.TestCase):
    def test_store_is_private_atomic_and_bounded(self):
        d = Path(tempfile.mkdtemp(prefix="vh-quick-"))
        st = QuickStore(d)
        self.assertIsNone(st.current())
        st.set_current("abc")
        self.assertEqual(oct((d / "quick.json").stat().st_mode & 0o777), "0o600")
        self.assertTrue(st.is_quick("abc"))
        st.retire("abc")
        self.assertIsNone(st.current())
        self.assertTrue(st.is_quick("abc"))  # retired ids stay recognised so normal mode can never adopt them

    def test_retired_ids_are_never_evicted(self):
        d = Path(tempfile.mkdtemp(prefix="vh-quick-"))
        st = QuickStore(d)
        for i in range(450):
            st.retire("r%d" % i)
        for i in range(450):
            self.assertTrue(st.is_quick("r%d" % i), i)  # the very first ones too
        self.assertIn("r0", st.hidden_ids())
        self.assertEqual(len(QuickStore(d).hidden_ids()), 450)  # survives a restart

    def test_corrupt_file_fails_closed_to_no_reference(self):
        d = Path(tempfile.mkdtemp(prefix="vh-quick-"))
        (d / "quick.json").write_text("{not json")
        self.assertIsNone(QuickStore(d).current())


class FakeClient:
    def __init__(self, info):
        self.info, self.calls = info, []

    async def rpc(self, method, **kw):
        self.calls.append((method, kw))
        if method == "session.create":
            return {"session_id": "live-1", "stored_session_id": "stored-1"}
        if method == "session.resume":
            return {"session_id": "live-2", "stored_session_id": kw["session_id"]}
        if method == "session.info":
            return self.info
        return {}


class WorkerOpenTests(unittest.IsolatedAsyncioTestCase):
    """The real worker opens a quick conversation exactly like a normal one: no refusal, no extra gateway RPCs."""

    def make(self):
        w = worker.Worker()
        client = FakeClient({})

        async def connect():
            w.client = client
        w.connect = connect

        async def noop():
            return None
        w.pump = noop
        return w, client

    async def test_quick_flag_does_not_refuse_or_change_the_open(self):
        worker.check_quick_home = lambda: None  # home check has its own tests below
        for sid, method in ((None, "session.create"), ("stored-9", "session.resume")):
            for flag in (False, True, 1):
                w, client = self.make()
                res = await w.handle({"cmd": "open", "session_id": sid, "quick": flag})
                self.assertEqual([c[0] for c in client.calls], [method], (sid, flag))
                self.assertEqual(res["session_id"], "stored-9" if sid else "stored-1")
                if sid:
                    self.assertEqual(client.calls[0][1]["session_id"], "stored-9")
                else:
                    self.assertEqual(client.calls[0][1], {"source": "gui"})

    async def test_forged_quick_open_in_another_home_is_refused_before_any_gateway_contact(self):
        import types
        fake = {"hermes_constants": types.ModuleType("hermes_constants"), "hermes_cli": types.ModuleType("hermes_cli"),
                "hermes_cli.profiles": types.ModuleType("hermes_cli.profiles")}
        homes = {"effective": Path(tempfile.mkdtemp(prefix="vh-home-"))}
        fake["hermes_constants"].get_hermes_home = lambda: homes["effective"]
        fake["hermes_cli.profiles"].get_profile_dir = lambda name: Path("/nonexistent-default-home")
        saved = {k: sys.modules.get(k) for k in fake}
        sys.modules.update(fake)
        try:
            real = Path(worker.__file__)  # reload the real function: earlier tests replaced it with a stub
            import importlib
            importlib.reload(worker)
            w, client = self.make()
            with self.assertRaises(ValueError):
                await w.handle({"cmd": "open", "session_id": None, "quick": True})
            self.assertEqual(client.calls, [])
            homes["effective"] = Path("/nonexistent-default-home")  # the worker really IS the default home
            worker.check_quick_home()
            # a normal open (no quick flag) never runs the home check
            homes["effective"] = Path(tempfile.mkdtemp(prefix="vh-home-"))
            res = await w.handle({"cmd": "open", "session_id": None})
            self.assertEqual(res["session_id"], "stored-1")
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
            importlib.reload(worker)

    async def test_worker_sends_no_memory_policy_flags(self):
        worker.check_quick_home = lambda: None
        w, client = self.make()
        await w.handle({"cmd": "open", "session_id": None, "quick": True})
        for _, kw in client.calls:
            self.assertFalse({"ignore_rules", "memory", "skip_memory", "no_memory"} & set(kw))


class GatewayBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_quick_only_on_default_profile_and_otherwise_uses_normal_path(self):
        from voice_hermes.backend import GatewayBackend
        gb = GatewayBackend.__new__(GatewayBackend)
        gb._worker_for = None  # reaching it would raise TypeError: a non-default quick open must stop earlier
        with self.assertRaises(BackendError):
            await gb.open("alpha", None, quick=True)

        calls = []

        class W:
            async def call(self, cmd, **kw):
                calls.append((cmd, kw))
                return {"session_id": "stored-1"}

            async def stop(self):
                calls.append(("stop", {}))

        async def worker_for(profile):
            calls.append(("worker_for", profile))
            return W()
        gb._worker_for = worker_for
        gb.config = type("C", (), {"state_dir": Path(tempfile.mkdtemp(prefix="vh-gb-"))})()
        sess = await gb.open("default", "stored-1", quick=True)
        self.assertEqual(sess.session_id, "stored-1")
        self.assertEqual(calls[0], ("worker_for", "default"))
        self.assertEqual(calls[1][0], "open")
        self.assertEqual(calls[1][1]["session_id"], "stored-1")
        self.assertIs(calls[1][1]["quick"], True)  # the worker re-checks its own home; backend forcing alone is not trusted

    def test_sources_carry_no_refusal_layer_or_memory_policy_claims(self):
        for name in ("worker.py", "backend.py", "app.py", "quick.py"):
            src = (Path(worker.__file__).with_name(name)).read_text()
            for bad in ("quick_supported", "memory_writes_blocked", "QUICK_UNAVAILABLE_REASON", "quick_unavailable",
                        "quick call unavailable", "ignore_rules"):
                self.assertNotIn(bad, src, (name, bad))


if __name__ == "__main__":
    unittest.main()
