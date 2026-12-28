"""Regression tests for the eight findings of the independent GPT-Live review (cache/scratch/gpt-live-independent-review.md)
plus the hard availability gate. Provider = protocol FIXTURE (see test_live.py); nothing here proves real Live works.
No network, no paid call, no real gateway/worker process is started."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import WSMsgType  # noqa: E402

from fakes import make_config  # noqa: E402
from test_live import STARTED, VALID, LiveBase  # noqa: E402
from voice_hermes import backend as backend_mod  # noqa: E402
from voice_hermes import live as live_mod  # noqa: E402
from voice_hermes.live import LiveStatusStore, LiveStore, WsProvider, readiness, validation_ok  # noqa: E402


def final(cfg):
    return LiveStatusStore(cfg.state_dir).last()["last_final"]


# ---- hard gate: unavailable whatever the provider account holds ------------------------------------------------------
class GateTests(LiveBase):
    integration = False  # production default: Hermes memory/persona integration does NOT exist

    async def status(self):
        return await (await self.http.get(self.base + "/api/live")).json()

    async def test_unavailable_even_with_flag_valid_record_key_and_funds(self):
        st = await self.status()
        self.assertFalse(st["available"])
        self.assertEqual(st["state"], "unverified_provider_acceptance")
        self.assertIn("UNVERIFIED_PROVIDER_ACCEPTANCE", st["message"])
        self.assertIn("even if the provider account has funds", st["detail"])
        ws = await self.live_ws()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["code"], "unverified_provider_acceptance")
        self.assertEqual(self.provider.connects, 0)  # the provider is never contacted
        self.assertEqual(self.backend.live_opened + self.backend.quick_opened + self.backend.opened, [])

    async def test_shipped_default_of_the_gate_is_closed(self):
        src = Path(live_mod.__file__).read_text()
        self.assertRegex(src, r"(?m)^PROVIDER_ACCEPTANCE_VERIFIED = False\b")

    async def test_flag_off_still_shows_every_blocker_including_the_recorded_quota_one(self):
        cfg = make_config(live_trial=False)
        (cfg.state_dir / "live-readiness.json").write_text(json.dumps({"validated": False, "error_code": "credit_balance_exhausted"}))
        info = readiness(cfg, LiveStore(cfg.state_dir), LiveStatusStore(cfg.state_dir), {})
        self.assertEqual(info["state"], "disabled")
        self.assertFalse(info["available"])
        self.assertIn("no credit left", info["detail"])  # the real, sanitised blocker, not "missing credentials"
        self.assertIn("memory", info["detail"])
        self.assertNotIn("credentials", info["detail"])
        self.assertEqual(len(info["blockers"]), 3)

    async def test_funds_alone_never_make_it_ready(self):
        cfg = make_config(live_trial=True)
        (cfg.state_dir / "live-readiness.json").write_text(json.dumps(VALID))
        info = readiness(cfg, LiveStore(cfg.state_dir), LiveStatusStore(cfg.state_dir), {"OPENAI_API_KEY": "k"})
        self.assertFalse(info["available"])
        self.assertEqual(info["state"], "unverified_provider_acceptance")

    async def test_validation_needs_memory_delegation_and_foreground_fields(self):
        self.assertTrue(validation_ok(VALID, "gpt-live-1.1"))
        for k in ("memory_persona_verified", "delegation_verified", "foreground_verified", "startup_confirmed", "close_confirmed"):
            self.assertFalse(validation_ok({**VALID, k: False}, "gpt-live-1.1"), k)
            self.assertFalse(validation_ok({k2: v for k2, v in VALID.items() if k2 != k}, "gpt-live-1.1"), k)
        # startup + close alone (the old record) no longer counts
        self.assertFalse(validation_ok({"validated": True, "model": "gpt-live-1.1", "transport": "websocket",
                                        "startup_confirmed": True, "close_confirmed": True}, "gpt-live-1.1"))

    async def test_statuses_with_provider_unreachable_text_are_sanitised(self):
        (self.cfg.state_dir / "live-readiness.json").write_text(json.dumps({"validated": False, "error_code": "sk-RAW secret"}))
        st = await self.status()
        self.assertNotIn("sk-", json.dumps(st))


# ---- 1. WsProvider.connect cancellation -------------------------------------------------------------------------------
class FakeHttp:
    instances = []

    def __init__(self, *a, **k):
        self.closed, self.gate = False, asyncio.Event()
        FakeHttp.instances.append(self)

    async def ws_connect(self, *a, **k):
        await self.gate.wait()

    async def close(self):
        self.closed = True


class WsProviderCancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_mid_connect_closes_http_session(self):
        FakeHttp.instances = []
        with mock.patch("aiohttp.ClientSession", FakeHttp):
            task = asyncio.ensure_future(WsProvider("wss://x.invalid", key_fn=lambda: "k").connect(5))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(FakeHttp.instances), 1)
        self.assertTrue(FakeHttp.instances[0].closed)

    async def test_handshake_failure_still_closes_http_and_is_sanitised(self):
        FakeHttp.instances = []

        class Boom(FakeHttp):
            async def ws_connect(self, *a, **k):
                raise OSError("RAW sk-leak")
        with mock.patch("aiohttp.ClientSession", Boom):
            with self.assertRaises(live_mod.ProviderError) as cm:
                await WsProvider("wss://x.invalid", key_fn=lambda: "k").connect(5)
        self.assertEqual(cm.exception.code, "provider_unavailable")
        self.assertTrue(FakeHttp.instances[0].closed)


# ---- 2. session.close after session.start, with a receiver ------------------------------------------------------------
class CloseAfterStartTests(LiveBase):
    async def test_abort_after_start_sent_still_sends_bounded_close_and_records_confirmed(self):
        self.provider.auto_start = False
        await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        await self.clear()  # aborts during startup: session.started never seen
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())
        await self.until(lambda: final(self.cfg) == "confirmed")

    async def test_unconfirmed_is_recorded_honestly_when_provider_never_answers_close(self):
        self.provider.auto_start = False
        self.provider.confirm_close = False
        await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        await self.clear()
        await self.until(lambda: self.provider.conn.closed, timeout=3)
        self.assertIn("session.close", self.provider.conn.types())
        await self.until(lambda: final(self.cfg) == "unconfirmed")

    async def test_late_startup_success_after_logout_is_closed_and_observed(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        await self.http.post(self.base + "/api/logout", json={}, headers={"Origin": self.base, "X-CSRF-Token": self.csrf})
        self.push(dict(STARTED))  # provider answers late
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())
        await self.until(lambda: final(self.cfg) == "confirmed")
        await self.until(lambda: not self.server.app["live_calls"])
        await ws.close()

    async def test_started_but_invalid_before_pump_waits_for_session_closed_with_a_receiver(self):
        # startup succeeded, then the call is no longer valid BEFORE the provider pump exists
        with mock.patch.object(live_mod.LiveCall, "_valid", lambda self: False):
            ws = await self.live_ws()
            data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
            await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())
        self.assertEqual(final(self.cfg), "confirmed")  # the drain observed session.closed instead of timing out
        self.assertEqual(LiveStore(self.cfg.state_dir).used_today() > 0, True)

    async def test_provider_rejected_start_sends_no_close_and_records_no_final(self):
        self.provider.start_error = "credit_balance_exhausted"
        ws = await self.live_ws()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        await self.until(lambda: self.provider.conn.closed)
        self.assertNotIn("session.close", self.provider.conn.types())
        self.assertIsNone(final(self.cfg))


# ---- 3. delegation dedupe ---------------------------------------------------------------------------------------------
class DedupeTests(LiveBase):
    async def test_duplicate_id_after_completion_runs_backend_once(self):
        ws, _ = await self.start_live()
        self.say_user("what is on my calendar")
        self.delegate("item_dup1")
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        sess = self.backend.sessions[-1]
        sess.events.put_nowait({"type": "complete", "text": "Nothing today."})
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        self.say_user("and also tomorrow")  # fresh speech would otherwise make a re-run look legitimate
        self.delegate("item_dup1")
        self.delegate("item_dup1")
        await asyncio.sleep(0.2)
        self.assertEqual(len(sess.submits), 1)
        self.assertEqual(len(self.backend.live_opened), 1)
        self.assertEqual(len([e for e in self.provider.conn.sent if e["type"].endswith(".append")]), 1)

    async def test_duplicate_while_in_flight_neither_runs_nor_disturbs_the_first(self):
        ws, _ = await self.start_live()
        self.say_user("run it")
        self.delegate("item_dup2")
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        self.delegate("item_dup2")
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.backend.sessions[-1].submits), 1)
        self.assertEqual([e for e in self.provider.conn.sent if e["type"].endswith(".append")], [])

    async def test_bound_terminates_the_call_instead_of_evicting_ids(self):
        with mock.patch.object(live_mod, "MAX_DELEGATIONS_PER_CALL", 2):
            ws, _ = await self.start_live()
            self.delegate("item_a")
            self.delegate("item_b")
            self.delegate("item_c")  # over the bound
            data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
            self.assertEqual(data["reason"], "delegation_limit")
            await self.until(lambda: self.provider.conn.closed)
            self.assertIn("session.close", self.provider.conn.types())


# ---- 4. timestamps / resumed context ----------------------------------------------------------------------------------
class TimestampTests(LiveBase):
    cfg_kw = {**LiveBase.cfg_kw, "live_settle": 0.3}

    def frag(self, role, text, start, end=None):
        self.push({"type": "session.%s_transcript.delta" % ("input" if role == "user" else "output"), "delta": text,
                   "start_ms": start, "end_ms": end if end is not None else start + 10})

    def deleg(self, did, offset):
        self.push({"type": "session.delegation.created", "offset_ms": offset,
                   "delegation": {"id": did, "type": "delegation", "target": "client"}})

    async def submitted(self):
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        return self.backend.sessions[-1].submits[0][0]

    async def test_a_later_request_is_not_mistaken_for_the_delegated_one(self):
        ws, _ = await self.start_live()
        self.frag("user", "book a table for two", 100)
        self.deleg("item_t1", 400)
        self.frag("user", " and then call my mother", 900)  # the NEXT request, after the delegation's own offset
        text = await self.submitted()
        self.assertIn("book a table for two", text)
        self.assertNotIn("call my mother", text)

    async def test_late_fragment_inside_the_delegation_timeframe_is_included(self):
        ws, _ = await self.start_live()
        self.frag("user", "book a table", 100)
        self.deleg("item_t2", 400)
        self.frag("user", " for two people", 300)  # arrives after the event, but belongs before its offset
        text = await self.submitted()
        self.assertIn("book a table for two people", text)

    async def test_no_request_before_the_offset_fails_closed(self):
        ws, _ = await self.start_live()
        self.frag("user", "something said afterwards", 900)
        self.deleg("item_t3", 100)
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        self.assertEqual(self.backend.live_opened, [])  # nothing is run
        self.assertIn("didn't catch", self.provider.conn.sent[-1]["content"])

    async def test_same_request_is_not_executed_again_by_a_second_delegation(self):
        ws, _ = await self.start_live()
        self.frag("user", "send the report", 100)
        self.deleg("item_t4", 400)
        await self.submitted()
        sess = self.backend.sessions[-1]
        sess.events.put_nowait({"type": "complete", "text": "Sent."})  # the first delegation is finished: lane is free
        await self.until(lambda: any(e["type"].endswith(".append") for e in self.provider.conn.sent))
        self.deleg("item_t5", 800)  # a different id, but no new user speech
        await self.until(lambda: len([e for e in self.provider.conn.sent if e["type"].endswith(".append")]) == 2)
        self.assertIn("didn't catch", self.provider.conn.sent[-1]["content"])
        self.assertEqual(len(sess.submits), 1)

    async def test_fragments_without_timestamps_use_arrival_order_at_the_event(self):
        ws, _ = await self.start_live()
        self.push({"type": "session.input_transcript.delta", "delta": "first request"})
        self.push({"type": "session.delegation.created", "delegation": {"id": "item_t6", "type": "delegation", "target": "client"}})
        self.push({"type": "session.input_transcript.delta", "delta": " second request"})
        text = await self.submitted()
        self.assertIn("first request", text)
        self.assertNotIn("second request", text)

    async def test_resumed_history_is_in_the_first_delegation_context(self):
        store = LiveStore(self.cfg.state_dir)
        conv = store.ensure()
        store.append(conv, "user", "move my dentist visit")
        store.append(conv, "assistant", "To Thursday at 9, should I confirm?")
        ws, _ = await self.start_live()
        self.frag("user", "yes", 50)
        self.deleg("item_t7", 200)
        text = await self.submitted()
        self.assertIn("yes", text)
        ctx = self.backend.sessions[-1].contexts[0]  # earlier spoken turns ride as the voice-live surface's voice_context
        self.assertIn("To Thursday at 9, should I confirm?", ctx)
        self.assertIn("move my dentist visit", ctx)


# ---- 5. late/cancelled backend open ----------------------------------------------------------------------------------
class OpenRaceTests(LiveBase):
    cfg_kw = {**LiveBase.cfg_kw, "live_open_release": 0.4}

    async def test_open_completing_after_clear_is_retired_durably_and_released(self):
        gate = asyncio.Event()
        self.backend.live_open_gate = gate
        ws, _ = await self.start_live()
        self.say_user("slow open")
        self.delegate()
        await self.until(lambda: self.backend.live_opened)
        await self.clear()
        gate.set()
        await asyncio.sleep(0.1)
        s = self.backend.sessions[-1]
        self.assertTrue(s.closed)
        store = LiveStore(self.cfg.state_dir)
        self.assertIsNone(store.gateway_id())
        self.assertTrue(store.is_live_gateway(s.session_id))  # never discoverable as a normal topic
        r = await self.http.get(self.base + "/api/profiles/default/sessions")
        if r.status == 200:
            self.assertNotIn(s.session_id, json.dumps(await r.json()))

    async def test_call_ended_while_open_in_flight_waits_then_releases_and_retires(self):
        gate = asyncio.Event()
        self.backend.live_open_gate = gate
        ws, _ = await self.start_live()
        self.say_user("slow open")
        self.delegate()
        await self.until(lambda: self.backend.live_opened)
        asyncio.get_running_loop().call_later(0.1, gate.set)
        await ws.send_json({"type": "end"})  # cancels the delegation task mid-open
        await self.until(lambda: not self.server.app["live_calls"], timeout=5)
        s = self.backend.sessions[-1]
        self.assertTrue(s.closed)
        self.assertTrue(LiveStore(self.cfg.state_dir).is_live_gateway(s.session_id))

    async def test_open_outliving_the_cleanup_bound_is_discarded_when_it_lands(self):
        gate = asyncio.Event()
        self.backend.live_open_gate = gate
        ws, _ = await self.start_live()
        self.say_user("very slow open")
        self.delegate()
        await self.until(lambda: self.backend.live_opened)
        await ws.send_json({"type": "end"})
        await self.until(lambda: not self.server.app["live_calls"], timeout=5)  # cleanup gave up waiting (0.4 s)
        gate.set()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].closed)
        self.assertTrue(LiveStore(self.cfg.state_dir).is_live_gateway(self.backend.sessions[-1].session_id))

    async def test_open_failure_creates_nothing_to_retire(self):
        self.backend.live_open_error = "boom"
        ws, _ = await self.start_live()
        self.say_user("hello hermes")
        self.delegate()
        await self.until(lambda: any(e["type"].endswith(".append") for e in self.provider.conn.sent))
        self.assertEqual(LiveStore(self.cfg.state_dir).hidden_gateway_ids(), set())


# ---- 6/8. config and effective model ----------------------------------------------------------------------------------
class SessionConfigTests(LiveBase):
    async def test_store_is_explicitly_false(self):
        ws, _ = await self.start_live()
        self.assertIs(self.provider.conn.sent[0]["session"]["store"], False)

    async def test_ready_reports_the_provider_validated_model(self):
        ws = await self.live_ws()
        ready, _ = await self.recv_until(ws, lambda m: m["type"] in ("ready", "closed"))
        self.assertEqual(ready["type"], "ready")
        self.assertEqual(ready["model"], "gpt-live-1.1")

    async def test_snapshot_suffix_is_accepted_and_shown(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        self.push({"type": "session.started", "session": {"id": "s", "model": "gpt-live-1.1-2026-01-01"}})
        ready, _ = await self.recv_until(ws, lambda m: m["type"] in ("ready", "closed"))
        self.assertEqual(ready["type"], "ready")
        self.assertEqual(ready["model"], "gpt-live-1.1-2026-01-01")

    async def _expect_mismatch(self, started):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        self.push(started)
        seen, got = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(seen["code"], "model_mismatch")
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())  # a session WAS started at the provider: close it
        return got

    async def test_mismatched_model_fails_and_closes_the_provider_session(self):
        got = await self._expect_mismatch({"type": "session.started", "session": {"id": "s", "model": "other-model"}})
        self.assertNotIn("ready", [m["type"] for m in got])

    async def test_unreported_model_fails_closed(self):
        got = await self._expect_mismatch({"type": "session.started", "session": {"id": "s"}})
        self.assertNotIn("ready", [m["type"] for m in got])

    async def test_prefix_lookalike_model_is_not_accepted(self):
        self.assertFalse(live_mod._model_matches("gpt-live-1.10", "gpt-live-1.1"))
        self.assertTrue(live_mod._model_matches("gpt-live-1.1", "gpt-live-1.1"))


class StoreHideTests(unittest.TestCase):
    def test_hide_gateway_is_durable_idempotent_and_validated(self):
        cfg = make_config()
        st = LiveStore(cfg.state_dir)
        self.assertFalse(st.hide_gateway(None))
        self.assertFalse(st.hide_gateway(""))
        self.assertTrue(st.hide_gateway("gw-x"))
        self.assertTrue(st.hide_gateway("gw-x"))
        self.assertEqual(LiveStore(cfg.state_dir).hidden_gateway_ids(), {"gw-x"})
        self.assertEqual(LiveStore(cfg.state_dir)._data()["retired_gateway"], ["gw-x"])


# ---- backend.open (real GatewayBackend code) cancellation races --------------------------------------------------------
class FakeProc:
    def __init__(self, hang_wait=False):
        self.returncode, self.terminated, self.hang_wait = None, 0, hang_wait
        self.stdin = mock.Mock()
        self.stdin.drain = mock.AsyncMock()

    async def wait(self):
        await asyncio.sleep(3600) if self.hang_wait else None
        self.returncode = 0

    def terminate(self):
        self.terminated += 1


class BackendOpenCancellationTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        be = backend_mod.GatewayBackend(make_config())
        be._profile_home = mock.AsyncMock(return_value=Path("/nonexistent-home"))
        return be

    def patch_worker(self, call):
        stops = []

        async def start(w):
            w.proc = FakeProc()

        async def stop(w):
            stops.append(w)
        return stops, mock.patch.multiple(backend_mod.WorkerProcess, start=start, stop=stop, call=call)

    async def test_cancel_during_open_call_stops_the_worker(self):
        entered = asyncio.Event()

        async def call(w, cmd, timeout=90.0, **p):
            entered.set()
            await asyncio.sleep(3600)
        stops, patcher = self.patch_worker(call)
        with patcher:
            task = asyncio.ensure_future(self.make().open("default", None, live=True))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(stops), 1)  # before the fix a CancelledError skipped `except Exception` and leaked the worker

    async def test_failed_open_stops_the_worker(self):
        async def call(w, cmd, timeout=90.0, **p):
            raise backend_mod.BackendError("nope")
        stops, patcher = self.patch_worker(call)
        with patcher, self.assertRaises(backend_mod.BackendError):
            await self.make().open("default", None, live=True)
        self.assertEqual(len(stops), 1)

    async def test_malformed_open_reply_stops_the_worker(self):
        async def call(w, cmd, timeout=90.0, **p):
            return {}
        stops, patcher = self.patch_worker(call)
        with patcher, self.assertRaises(KeyError):
            await self.make().open("default", None, live=True)
        self.assertEqual(len(stops), 1)

    async def test_cancel_during_worker_spawn_stops_the_worker(self):
        stops = []

        async def start(w):
            w.proc = FakeProc()
            await asyncio.sleep(3600)

        async def stop(w):
            stops.append(w)
        with mock.patch.multiple(backend_mod.WorkerProcess, start=start, stop=stop):
            task = asyncio.ensure_future(self.make().open("default", None, live=True))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(stops), 1)

    async def test_stop_cancelled_while_waiting_still_terminates_the_process(self):
        w = backend_mod.WorkerProcess(make_config(), None)
        w.proc = FakeProc(hang_wait=True)
        w._reader = asyncio.ensure_future(asyncio.sleep(3600))
        task = asyncio.ensure_future(w.stop())
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(w.proc.terminated, 1)
        await asyncio.sleep(0)
        self.assertTrue(w._reader.cancelled())

    async def test_call_cancelled_during_drain_leaves_no_pending_entry(self):
        w = backend_mod.WorkerProcess(make_config(), None)
        w.proc = FakeProc()
        w.proc.stdin.drain = mock.AsyncMock(side_effect=lambda: asyncio.sleep(3600))
        task = asyncio.ensure_future(w.call("x"))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(w._pending, {})


if __name__ == "__main__":
    unittest.main()
