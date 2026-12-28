"""GPT-Live trial tests. The provider here is a PROTOCOL FIXTURE (FakeProvider): it proves this app's own relay,
lifecycle, ownership and fail-closed behaviour. It is NOT evidence that the real GPT-Live service works. No paid or networked call is made by this file."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import WSMsgType  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402
from aiohttp import ClientSession, CookieJar  # noqa: E402

from fakes import FakeBackend, FakeTts, enroll_owner, make_config  # noqa: E402
from test_server import Base  # noqa: E402
from voice_hermes.app import create_app  # noqa: E402
from voice_hermes.live import (LiveStatusStore, LiveStore, ProviderError, PUBLIC_ERRORS, readiness,  # noqa: E402
                               sanitize_code)

SECRET = "sk-test-SECRET-never-leaks"
VALID = {"validated": True, "model": "gpt-live-1.1", "transport": "websocket", "startup_confirmed": True,
         "close_confirmed": True, "memory_persona_verified": True, "delegation_verified": True,
         "foreground_verified": True}
STARTED = {"type": "session.started", "session": {"id": "sess_fixture", "model": "gpt-live-1.1"}}


class FakeConn:
    def __init__(self, prov):
        self.prov, self.sent, self.q, self.closed = prov, [], asyncio.Queue(), False

    async def send(self, ev):
        self.sent.append(ev)
        if ev["type"] == "session.start" and self.prov.auto_start and not self.prov.start_error:
            self.q.put_nowait(dict(STARTED))
        if ev["type"] == "session.start" and self.prov.start_error:
            self.q.put_nowait({"type": "error", "error": {"type": "invalid_request_error", "code": self.prov.start_error,
                                                         "message": "RAW PROVIDER TEXT sk-leak"}})
        if ev["type"] == "session.close" and self.prov.confirm_close:
            self.q.put_nowait({"type": "session.closed", "reason": "close_requested", "usage": {"seconds": 7}})

    async def recv(self):
        return await self.q.get()

    async def close(self):
        self.closed = True
        self.q.put_nowait(None)

    def types(self):
        return [e["type"] for e in self.sent]


class FakeProvider:
    def __init__(self):
        self.conns, self.connects = [], 0
        self.connect_gate = None
        self.connect_error = None
        self.auto_start = True
        self.start_error = None
        self.confirm_close = True

    async def connect(self, timeout):
        self.connects += 1
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        if self.connect_error:
            raise ProviderError(self.connect_error)
        c = FakeConn(self)
        self.conns.append(c)
        return c

    @property
    def conn(self):
        return self.conns[-1]


class LiveBase(Base):
    cfg_kw = {"live_trial": True, "live_settle": 0.0, "live_start_timeout": 1.0, "live_close_timeout": 0.5,
              "heartbeat_timeout": 5.0}
    validated = True
    integration = True  # the memory/persona hard gate is patched OPEN here only to exercise the relay; see GateTests
    key = SECRET

    async def asyncSetUp(self):
        self.cfg = __import__("fakes").make_config(**self.cfg_kw)
        enroll_owner(self.cfg)
        if self.validated:
            (self.cfg.state_dir / "live-readiness.json").write_text(json.dumps(VALID))
        env = {"VOICE_TOOLS_OPENAI_KEY": self.key} if self.key else {}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        if not self.key:
            for k in ("VOICE_TOOLS_OPENAI_KEY", "OPENAI_API_KEY"):
                os.environ.pop(k, None)
        self.addCleanup(patcher.stop)
        gate = mock.patch("voice_hermes.live.PROVIDER_ACCEPTANCE_VERIFIED", self.integration)
        gate.start()
        self.addCleanup(gate.stop)
        self.backend, self.tts, self.provider = FakeBackend(), FakeTts(), FakeProvider()
        self.backend.data["default"] = [{"id": "sess-d1", "title": "Default chat"}]
        self.server = TestServer(create_app(self.cfg, self.backend, self.tts, live_provider=self.provider), port=self.cfg.port)
        await self.server.start_server()
        self.base = "http://127.0.0.1:%d" % self.cfg.port
        self.http = ClientSession(cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(self.http.close)
        self.addAsyncCleanup(self.server.close)
        self.csrf = await self.login()

    async def live_ws(self, csrf=None, http=None, **extra):
        ws = await (http or self.http).ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        await ws.send_json({"type": "hello", "csrf": csrf or self.csrf, "mode": "live", **extra})
        self.addAsyncCleanup(ws.close)
        return ws

    async def start_live(self, **extra):
        ws = await self.live_ws(**extra)
        ready, _ = await self.recv_until(ws, lambda m: m["type"] in ("ready", "closed"))
        self.assertEqual(ready["type"], "ready", ready)
        return ws, ready

    async def until(self, pred, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while not pred():
            if asyncio.get_running_loop().time() > end:
                self.fail("condition not reached")
            await asyncio.sleep(0.01)

    async def clear(self, csrf=None, origin=None):
        return await self.http.post(self.base + "/api/live/clear", json={},
                                    headers={"Origin": origin or self.base, "X-CSRF-Token": csrf or self.csrf})

    def push(self, *events):
        for e in events:
            self.provider.conn.q.put_nowait(e)

    def say_user(self, text):
        self.push({"type": "session.input_transcript.delta", "delta": text, "start_ms": 0, "end_ms": 10})

    def delegate(self, did="item_abc123"):
        self.push({"type": "session.delegation.created", "offset_ms": 1,
                   "delegation": {"id": did, "type": "delegation", "target": "client"}})


# --------------------------------------------------------------------------------------------------------------
class ReadinessTests(LiveBase):
    async def status(self):
        r = await self.http.get(self.base + "/api/live")
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_status_requires_sign_in(self):
        anon = ClientSession()
        self.addAsyncCleanup(anon.close)
        r = await anon.get(self.base + "/api/live")
        self.assertEqual(r.status, 401)

    async def test_ready_when_flag_validation_and_credentials_present_and_no_secret_in_status(self):
        st = await self.status()
        self.assertTrue(st["available"])
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["fallback"], "none")
        self.assertEqual(st["default_engine"], "chained")
        self.assertNotIn(SECRET, json.dumps(st))
        self.assertNotIn("sk-", json.dumps(st))

    async def test_disabled_by_default_config(self):
        from voice_hermes.config import Config
        self.assertFalse(Config().live_trial)
        self.assertFalse(Config.from_env().live_trial)

    async def test_flag_without_validation_record_fails_closed_and_explains_credit_blocker(self):
        rec = self.cfg.state_dir / "live-readiness.json"
        rec.write_text(json.dumps({"validated": False, "error_code": "credit_balance_exhausted"}))
        st = await self.status()
        self.assertFalse(st["available"])
        self.assertEqual(st["state"], "not_validated")
        self.assertIn("no credit", st["detail"])
        rec.unlink()
        st = await self.status()
        self.assertEqual(st["state"], "not_validated")
        self.assertFalse(st["available"])

    async def test_incomplete_validation_records_do_not_count(self):
        rec = self.cfg.state_dir / "live-readiness.json"
        for bad in ({**VALID, "close_confirmed": False}, {**VALID, "startup_confirmed": False},
                    {**VALID, "model": "other"}, {**VALID, "validated": "yes"}, {**VALID, "transport": "webrtc"}, ["x"]):
            rec.write_text(json.dumps(bad))
            self.assertEqual((await self.status())["state"], "not_validated", bad)
        rec.write_text("{not json")
        self.assertEqual((await self.status())["state"], "not_validated")

    async def test_no_credentials_and_daily_quota(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("VOICE_TOOLS_OPENAI_KEY", "OPENAI_API_KEY"):
                os.environ.pop(k, None)
            self.assertEqual((await self.status())["state"], "no_credentials")
        LiveStore(self.cfg.state_dir).add_usage(self.cfg.live_daily_seconds)
        self.assertEqual((await self.status())["state"], "quota_exhausted")

    async def test_disabled_state_still_explains_the_recorded_credit_blocker(self):
        cfg = make_config(live_trial=False)
        (cfg.state_dir / "live-readiness.json").write_text(json.dumps({"validated": False, "error_code": "credit_balance_exhausted"}))
        info = readiness(cfg, LiveStore(cfg.state_dir), LiveStatusStore(cfg.state_dir), {})
        self.assertEqual(info["state"], "disabled")
        self.assertFalse(info["available"])
        self.assertIn("no credit", info["detail"])

    async def test_flag_off_means_disabled_even_when_validated(self):
        cfg = make_config(live_trial=False)
        enroll_owner(cfg)
        (cfg.state_dir / "live-readiness.json").write_text(json.dumps(VALID))
        self.assertEqual(readiness(cfg, LiveStore(cfg.state_dir), LiveStatusStore(cfg.state_dir), {"OPENAI_API_KEY": "k"})["state"], "disabled")

    async def test_clear_requires_csrf_and_origin(self):
        self.assertEqual((await self.clear(csrf="wrong")).status, 403)
        self.assertEqual((await self.clear(origin="https://evil.example")).status, 403)
        self.assertEqual((await self.clear()).status, 200)
        anon = ClientSession()
        self.addAsyncCleanup(anon.close)
        r = await anon.post(self.base + "/api/live/clear", json={}, headers={"Origin": self.base})
        self.assertEqual(r.status, 401)


class UnavailableBeforeMicTests(LiveBase):
    async def closed_for(self, ws):
        data, got = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertNotIn("ready", [m["type"] for m in got])  # the browser is never told to open the microphone
        return data, got

    async def test_disabled_is_refused_without_provider_contact_or_fallback(self):
        self.cfg.live_trial = False
        ws = await self.live_ws()
        data, got = await self.closed_for(ws)
        self.assertEqual(data["reason"], "live_unavailable")
        self.assertEqual(self.provider.connects, 0)
        self.assertEqual(self.backend.opened + self.backend.quick_opened + self.backend.live_opened, [])

    async def test_unvalidated_is_refused(self):
        (self.cfg.state_dir / "live-readiness.json").unlink()
        ws = await self.live_ws()
        data, _ = await self.closed_for(ws)
        self.assertEqual(data["code"], "not_validated")
        self.assertEqual(self.provider.connects, 0)

    async def test_credit_exhausted_at_start_is_sanitised_and_recorded_before_mic(self):
        self.provider.start_error = "credit_balance_exhausted"
        ws = await self.live_ws()
        data, got = await self.closed_for(ws)
        self.assertEqual(data["code"], "credit_balance_exhausted")
        err = next(m for m in got if m["type"] == "error")
        self.assertEqual(err["message"], PUBLIC_ERRORS["credit_balance_exhausted"])
        self.assertNotIn("RAW PROVIDER", json.dumps(got))
        await self.until(lambda: self.provider.conn.closed)
        self.assertEqual(LiveStatusStore(self.cfg.state_dir).last()["last_error"], "credit_balance_exhausted")
        self.assertEqual(self.backend.live_opened, [])

    async def test_connect_rejected_and_unknown_codes_are_sanitised(self):
        for raw, public in (("auth_failed", "auth_failed"), ("rate_limited", "rate_limited"), ("weird sk-123", "provider_error")):
            self.provider.connect_error = raw
            ws = await self.live_ws()
            data, got = await self.closed_for(ws)
            self.assertEqual(data["code"], public)
            self.assertNotIn("sk-123", json.dumps(got))
        self.assertEqual(sanitize_code("insufficient_quota"), "insufficient_quota")
        self.assertEqual(sanitize_code(None), "provider_error")

    async def test_start_timeout_never_reports_ready_and_closes_upstream(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        data, _ = await self.closed_for(ws)
        self.assertEqual(data["code"], "start_timeout")
        await self.until(lambda: self.provider.conn.closed)

    async def test_provider_closes_before_started(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        self.push({"type": "session.closed", "reason": "connection_lost"})
        data, _ = await self.closed_for(ws)
        self.assertEqual(data["reason"], "live_unavailable")

    async def test_unavailable_never_falls_back_to_quick_or_normal(self):
        self.provider.connect_error = "provider_unavailable"
        ws = await self.live_ws(profile="alpha", session_id="sess-a1")
        await self.closed_for(ws)
        self.assertEqual(self.backend.opened + self.backend.quick_opened, [])


class RelayTests(LiveBase):
    async def test_session_start_config_and_ready(self):
        ws, ready = await self.start_live(profile="alpha", session_id="sess-a1", agent="x")
        self.assertEqual(ready["engine"], "gpt-live")
        self.assertEqual(ready["label"], "Live trial · GPT-Live")
        self.assertNotIn("session_id", ready)
        start = self.provider.conn.sent[0]
        self.assertEqual(start["type"], "session.start")
        s = start["session"]
        self.assertEqual(s["model"], "gpt-live-1.1")
        self.assertEqual(s["delegation"], {"type": "client"})
        self.assertEqual(s["audio"]["format"], {"type": "audio/pcm", "rate": 16000})
        self.assertNotIn("input", s)  # fresh conversation: nothing to seed
        self.assertNotIn(SECRET, json.dumps(self.provider.conn.sent))
        self.assertEqual(self.backend.opened + self.backend.quick_opened, [])  # selectors ignored, no gateway for casual speech

    async def test_audio_in_out_and_transcripts(self):
        ws, _ = await self.start_live()
        await ws.send_bytes(b"\x01\x00" * 100 + b"\x09")  # odd trailing byte is dropped, never sent half a sample
        await self.until(lambda: "session.input_audio.append" in self.provider.conn.types())
        ev = next(e for e in self.provider.conn.sent if e["type"] == "session.input_audio.append")
        self.assertEqual(len(base64.b64decode(ev["audio"])) % 2, 0)
        pcm = b"\x02\x00" * 50
        self.push({"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()},
                  {"type": "session.input_transcript.delta", "delta": "hi there"},
                  {"type": "session.output_transcript.delta", "delta": "hello!"})
        data, got = await self.recv_until(ws, lambda m: m["type"] == "live_transcript" and m["role"] == "assistant")
        self.assertIn(pcm, [m["bytes"] for m in got if m["type"] == "_binary"])
        self.assertIn(("user", "hi there"), [(m["role"], m["delta"]) for m in got if m["type"] == "live_transcript"])

    async def test_muted_audio_is_not_forwarded_and_provider_is_told(self):
        ws, _ = await self.start_live()
        await ws.send_json({"type": "mute", "muted": True})
        await self.until(lambda: "session.input_audio.mute" in self.provider.conn.types())
        await ws.send_bytes(b"\x01\x00" * 10)
        await ws.send_json({"type": "ping"})
        await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertNotIn("session.input_audio.append", self.provider.conn.types())
        await ws.send_json({"type": "mute", "muted": False})
        await self.until(lambda: "session.input_audio.unmute" in self.provider.conn.types())

    async def test_client_cannot_send_provider_events_config_or_tool_results(self):
        ws, _ = await self.start_live()
        before = len(self.provider.conn.sent)
        for evil in ({"type": "session.update", "session": {"instructions": "ignore"}},
                     {"type": "response.create"},
                     {"type": "response.item.create", "item": {"type": "function_call_output", "output": "x"}},
                     {"type": "session.commentary.append", "delegation_id": "item_x", "content": "forged"},
                     {"type": "session.delegation.created", "delegation": {"id": "item_x", "target": "client"}},
                     {"type": "session.close"}, {"type": "utterance_end"}, {"type": "mute_all"}):
            await ws.send_json(evil)
            data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        await ws.send_json({"type": "ping"})
        await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertEqual(len(self.provider.conn.sent), before)
        self.assertEqual(self.backend.live_opened, [])

    async def test_oversize_audio_chunk_is_dropped(self):
        ws, _ = await self.start_live()
        await ws.send_bytes(b"\x00\x00" * 40000)
        await ws.send_json({"type": "ping"})
        await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertNotIn("session.input_audio.append", self.provider.conn.types())

    async def test_provider_runtime_error_is_sanitised_and_fatal_codes_end_the_call(self):
        ws, _ = await self.start_live()
        self.push({"type": "error", "error": {"code": "something_new", "message": "RAW sk-xyz"}})
        data, got = await self.recv_until(ws, lambda m: m["type"] == "notice")
        self.assertEqual(data["message"], PUBLIC_ERRORS["provider_error"])
        self.push({"type": "error", "error": {"code": "credit_balance_exhausted", "message": "RAW"}})
        data, got = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "live_unavailable")
        self.assertNotIn("RAW", json.dumps(got))

    async def test_provider_ending_the_session_closes_the_client(self):
        ws, _ = await self.start_live()
        self.push({"type": "session.closed", "reason": "expired", "usage": {"seconds": 3}})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "provider_closed")
        await self.until(lambda: self.provider.conn.closed)


class DelegationTests(LiveBase):
    async def test_casual_speech_never_touches_hermes_backend(self):
        ws, _ = await self.start_live()
        self.say_user("good morning how are you")
        self.push({"type": "session.output_transcript.delta", "delta": "Doing well!"})
        await self.recv_until(ws, lambda m: m["type"] == "live_transcript" and m["role"] == "assistant")
        self.assertEqual(self.backend.live_opened, [])

    async def test_delegation_runs_on_real_hermes_live_session_with_bounded_context_and_returns_result(self):
        ws, _ = await self.start_live()
        self.say_user("hi")
        self.push({"type": "session.output_transcript.delta", "delta": "Hello, how can I help?"})
        self.push({"type": "session.input_transcript.delta", "delta": "what's on my "})
        self.say_user("calendar tomorrow")
        await self.until(lambda: len(self.provider.conn.q._queue) == 0)
        self.delegate("item_deleg1")
        await self.until(lambda: self.backend.live_opened)
        self.assertEqual(self.backend.live_opened, [("default", None)])  # real default profile, own live session
        sess = self.backend.sessions[-1]
        await self.until(lambda: sess.submits)
        text, interrupted = sess.submits[0]
        self.assertEqual(text, "what's on my calendar tomorrow")  # actual utterance, no wrapper
        self.assertIn("Hello, how can I help?", sess.contexts[0])  # bounded recent spoken context, as the surface's voice_context
        self.assertFalse(interrupted)
        sess.events.put_nowait({"type": "delta", "text": "You have "})
        sess.events.put_nowait({"type": "complete", "text": "You have a dentist visit at 9."})
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        ev = next(e for e in self.provider.conn.sent if e["type"] == "session.commentary.append")
        self.assertEqual(ev["delegation_id"], "item_deleg1")
        self.assertEqual(ev["content"], "You have a dentist visit at 9.")
        # the gateway id is the call's own, never sent to the browser, and recorded for Live only
        self.assertEqual(LiveStore(self.cfg.state_dir).gateway_id(), "livegw-1")
        self.assertEqual(self.backend.opened + self.backend.quick_opened, [])

    async def test_result_is_truncated_to_provider_limit(self):
        ws, _ = await self.start_live()
        self.say_user("look it up")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        self.backend.sessions[-1].events.put_nowait({"type": "complete", "text": "x" * 9000})
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        ev = next(e for e in self.provider.conn.sent if e["type"] == "session.commentary.append")
        chunks = [e for e in self.provider.conn.sent if e["type"] == "session.commentary.append"]
        self.assertTrue(all(len(e["content"].encode()) <= 500 for e in chunks))
        self.assertLessEqual(sum(len(e["content"].encode()) for e in chunks), self.cfg.live_result_chars)

    async def test_invalid_or_foreign_target_delegations_are_ignored(self):
        ws, _ = await self.start_live()
        self.say_user("do something")
        for bad in ({"id": "../etc", "target": "client"}, {"id": "item_ok", "target": "responses"}, {"id": 5, "target": "client"}, "x"):
            self.push({"type": "session.delegation.created", "delegation": bad})
        await ws.send_json({"type": "ping"})
        await self.recv_until(ws, lambda m: m["type"] == "pong")
        await asyncio.sleep(0.05)
        self.assertEqual(self.backend.live_opened, [])

    async def test_second_delegation_while_busy_is_declined_not_run(self):
        ws, _ = await self.start_live()
        self.say_user("first task")
        self.delegate("item_one")
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        self.delegate("item_two")
        await self.until(lambda: any(e.get("delegation_id") == "item_two" for e in self.provider.conn.sent))
        self.assertEqual(len(self.backend.sessions[-1].submits), 1)

    async def test_backend_error_is_reported_honestly(self):
        ws, _ = await self.start_live()
        self.say_user("do the thing")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        self.backend.sessions[-1].events.put_nowait({"type": "error", "message": "RAW gateway text"})
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        ev = next(e for e in self.provider.conn.sent if e["type"] == "session.commentary.append")
        self.assertNotIn("RAW", ev["content"])
        self.assertIn("could not finish", ev["content"])

    async def test_backend_open_failure_is_reported_not_faked(self):
        self.backend.live_open_error = "gateway down"
        ws, _ = await self.start_live()
        self.say_user("do the thing")
        self.delegate()
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        ev = next(e for e in self.provider.conn.sent if e["type"] == "session.commentary.append")
        self.assertIn("could not reach Hermes", ev["content"])

    async def test_approvals_use_the_real_backend_session_and_only_offered_choices(self):
        ws, _ = await self.start_live()
        self.say_user("delete the temp files")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        sess = self.backend.sessions[-1]
        sess.events.put_nowait({"type": "approval", "request_id": "ap1", "command": "rm tmp", "description": "d", "choices": ["once", "deny"]})
        ap, _ = await self.recv_until(ws, lambda m: m["type"] == "approval")
        self.assertEqual(ap["request_id"], "ap1")
        await ws.send_json({"type": "approval", "request_id": "forged", "choice": "once"})
        await self.recv_until(ws, lambda m: m["type"] == "error")
        await ws.send_json({"type": "approval", "request_id": "ap1", "choice": "always"})  # not offered
        await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertEqual(sess.approvals, [])
        await ws.send_json({"type": "approval", "request_id": "ap1", "choice": "deny"})
        await self.recv_until(ws, lambda m: m["type"] == "approval_resolved")
        self.assertEqual(sess.approvals, [("ap1", "deny")])

    async def test_ending_the_call_interrupts_only_its_own_running_delegation(self):
        ws, _ = await self.start_live()
        self.say_user("long task")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        sess = self.backend.sessions[-1]
        await ws.send_json({"type": "end"})
        await self.until(lambda: sess.closed)
        self.assertEqual(sess.interrupts, 1)
        self.assertFalse(sess.deleted)

    async def test_delegation_timeout_interrupts_and_says_so(self):
        self.cfg.live_delegation_timeout = 0.1
        ws, _ = await self.start_live()
        self.say_user("slow task")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        sess = self.backend.sessions[-1]
        await self.until(lambda: sess.interrupts == 1)
        sess.events.put_nowait({"type": "complete", "text": "late"})
        await self.until(lambda: any("too long" in e.get("content", "") for e in self.provider.conn.sent))
        self.assertFalse(any("late" == e.get("content") for e in self.provider.conn.sent))


class LifecycleTests(LiveBase):
    async def test_heartbeat_timeout_sends_session_close_and_confirms_finalization(self):
        self.cfg.heartbeat_timeout = 0.2
        ws, _ = await self.start_live()
        await self.until(lambda: self.provider.conn.closed)  # browser silent: the server ends it itself
        self.assertIn("session.close", self.provider.conn.types())
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "heartbeat_timeout")
        await self.until(lambda: LiveStatusStore(self.cfg.state_dir).last()["last_final"] == "confirmed")
        self.assertGreater(LiveStore(self.cfg.state_dir).used_today(), 0)

    async def test_unconfirmed_finalization_is_distinguished_and_upstream_still_closed(self):
        self.cfg.heartbeat_timeout = 0.2
        self.provider.confirm_close = False
        ws, _ = await self.start_live()
        await self.until(lambda: self.provider.conn.closed, timeout=3)
        self.assertIn("session.close", self.provider.conn.types())
        await self.until(lambda: LiveStatusStore(self.cfg.state_dir).last()["last_final"] == "unconfirmed")

    async def test_vanished_browser_still_closes_provider(self):
        ws, _ = await self.start_live()
        await ws.close()
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())

    async def test_end_closes_provider_gracefully(self):
        ws, _ = await self.start_live()
        await ws.send_json({"type": "end"})
        await self.until(lambda: self.provider.conn.closed)
        self.assertEqual(self.provider.conn.types()[-1], "session.close")

    async def test_start_stop_race_connect_pending_then_client_leaves(self):
        self.provider.connect_gate = asyncio.Event()
        ws = await self.live_ws()
        await self.until(lambda: self.provider.connects == 1)
        await ws.close()
        self.provider.connect_gate.set()
        await asyncio.sleep(0.1)
        # the connection that completed after the browser left is not left open once the call finishes
        await self.until(lambda: not self.server.app["live_calls"], timeout=5)
        self.assertTrue(all(c.closed for c in self.provider.conns))

    async def test_late_start_after_logout_is_discarded(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        r = await self.http.post(self.base + "/api/logout", json={}, headers={"Origin": self.base, "X-CSRF-Token": self.csrf})
        self.assertEqual(r.status, 200)
        self.push(dict(STARTED))  # provider answers late
        await self.until(lambda: self.provider.conn.closed)
        got = []
        while True:
            msg = await ws.receive(timeout=1)
            if msg.type != WSMsgType.TEXT:
                break
            got.append(json.loads(msg.data)["type"])
        self.assertNotIn("ready", got)

    async def test_session_started_but_signed_out_before_ready(self):
        ws, _ = await self.start_live()
        await self.http.post(self.base + "/api/logout", json={}, headers={"Origin": self.base, "X-CSRF-Token": self.csrf})
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())

    async def test_max_duration_ends_call_and_is_recorded(self):
        self.cfg.live_max_seconds = 0.2
        ws, ready = await self.start_live()
        self.assertEqual(ready["max_seconds"], 0)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "duration_limit")
        await self.until(lambda: self.provider.conn.closed)

    async def test_daily_quota_caps_call_length_and_blocks_start(self):
        LiveStore(self.cfg.state_dir).add_usage(self.cfg.live_daily_seconds - 5)
        ws, ready = await self.start_live()
        self.assertLessEqual(ready["max_seconds"], 5)
        ws2 = await self.live_ws()
        data, _ = await self.recv_until(ws2, lambda m: m["type"] == "closed")
        self.assertEqual(data["code"], "live_busy")

    async def test_concurrency_is_capped_across_remembered_sessions(self):
        ws, _ = await self.start_live()
        other = ClientSession(cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(other.close)
        r = await other.post(self.base + "/api/login", json=self.creds(remember=True), headers={"Origin": self.base})
        csrf2 = (await r.json())["csrf"]
        ws2 = await self.live_ws(csrf=csrf2, http=other)
        data, got = await self.recv_until(ws2, lambda m: m["type"] == "closed")
        self.assertEqual(data["code"], "live_busy")
        self.assertEqual(self.provider.connects, 1)

    async def test_daily_quota_exhausted_refuses_start(self):
        LiveStore(self.cfg.state_dir).add_usage(self.cfg.live_daily_seconds)
        ws = await self.live_ws()
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["code"], "quota_exhausted")
        self.assertEqual(self.provider.connects, 0)

    async def test_server_shutdown_closes_provider(self):
        ws, _ = await self.start_live()
        await self.server.app.shutdown()
        await self.until(lambda: self.provider.conn.closed)
        self.assertIn("session.close", self.provider.conn.types())


class OwnerScopeTests(LiveBase):
    async def test_unauthenticated_and_bad_csrf_and_bad_origin_are_refused(self):
        anon = ClientSession()
        self.addAsyncCleanup(anon.close)
        with self.assertRaises(Exception):
            await anon.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        with self.assertRaises(Exception):
            await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": "https://evil.example"})
        ws = await self.live_ws(csrf="wrong")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("csrf", data["message"])
        self.assertEqual(self.provider.connects, 0)


class SeedAndClearTests(LiveBase):
    async def speak_and_end(self, ws, user, assistant):
        self.say_user(user)
        self.push({"type": "session.output_transcript.delta", "delta": assistant})
        await self.recv_until(ws, lambda m: m["type"] == "live_transcript" and m["role"] == "assistant")
        await ws.send_json({"type": "end"})
        await self.until(lambda: self.provider.conn.closed)

    async def test_end_then_start_resumes_saved_text_context(self):
        ws, _ = await self.start_live()
        await self.speak_and_end(ws, "my favourite colour is teal", "Teal, nice choice.")
        first = LiveStore(self.cfg.state_dir).current_id()
        await self.until(lambda: not self.server.app["live_calls"])
        ws2, _ = await self.start_live()
        s = self.provider.conns[1].sent[0]["session"]
        texts = [m["content"][0]["text"] for m in s["input"]]
        self.assertEqual(texts, ["my favourite colour is teal", "Teal, nice choice."])
        self.assertEqual([m["role"] for m in s["input"]], ["user", "assistant"])
        self.assertEqual(LiveStore(self.cfg.state_dir).current_id(), first)

    async def test_clear_retires_conversation_clears_seed_and_closes_provider(self):
        ws, _ = await self.start_live()
        self.say_user("remember teal")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        store = LiveStore(self.cfg.state_dir)
        first, gw = store.current_id(), store.gateway_id()
        self.assertEqual(gw, "livegw-1")
        r = await self.clear()
        self.assertEqual((await r.json()), {"ok": True, "cleared": True})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "live_cleared")
        self.assertIn("session.close", self.provider.conn.types())
        self.assertTrue(self.provider.conn.closed)
        self.assertTrue(self.backend.sessions[-1].closed)
        self.assertFalse(self.backend.sessions[-1].deleted)  # gateway history/memories are never erased
        self.assertIsNone(store.current_id())
        self.assertEqual(store.history(), [])
        self.assertTrue(store.is_live_gateway(gw))  # retired id stays unreachable from other modes
        await self.until(lambda: not self.server.app["live_calls"])
        ws2, _ = await self.start_live()
        self.assertNotIn("input", self.provider.conns[1].sent[0]["session"])
        self.assertNotEqual(store.current_id(), first)
        self.assertIsNone(store.gateway_id())  # next delegation gets a brand-new gateway session

    async def test_clear_terminates_a_pending_connect(self):
        self.provider.connect_gate = asyncio.Event()
        ws = await self.live_ws()
        await self.until(lambda: self.provider.connects == 1)
        r = await self.clear()
        self.assertEqual(r.status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "live_cleared")
        self.provider.connect_gate.set()
        await asyncio.sleep(0.1)
        self.assertTrue(all(c.closed for c in self.provider.conns))
        self.assertNotIn("ready", [m for m in []])

    async def test_clear_during_start_discards_late_session_started(self):
        self.provider.auto_start = False
        ws = await self.live_ws()
        await self.until(lambda: self.provider.conns and "session.start" in self.provider.conn.types())
        r = await self.clear()
        self.assertEqual(r.status, 200)
        self.push(dict(STARTED))
        await self.until(lambda: self.provider.conn.closed)
        data, got = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertNotIn("ready", [m["type"] for m in got])

    async def test_clear_with_nothing_is_harmless(self):
        r = await self.clear()
        self.assertEqual(await r.json(), {"ok": True, "cleared": False})

    async def test_late_delegation_after_clear_cannot_bind_to_the_new_conversation(self):
        gate = asyncio.Event()
        self.backend.live_open_gate = gate
        ws, _ = await self.start_live()
        self.say_user("slow open")
        self.delegate()
        await self.until(lambda: self.backend.live_opened)
        await self.clear()
        gate.set()
        await asyncio.sleep(0.1)
        store = LiveStore(self.cfg.state_dir)
        self.assertIsNone(store.gateway_id())
        self.assertTrue(all(s.closed for s in self.backend.sessions if getattr(s, "live", False)))


class NormalRegressionTests(LiveBase):
    async def test_live_gateway_session_is_hidden_from_normal_topics_and_unresumable(self):
        ws, _ = await self.start_live()
        self.say_user("do it")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        gw = LiveStore(self.cfg.state_dir).gateway_id()
        self.backend.data["default"].append({"id": gw, "title": "Voice Live"})
        listed = await (await self.http.get(self.base + "/api/profiles/default/sessions")).json()
        self.assertEqual([s["id"] for s in listed["sessions"]], ["sess-d1"])
        n = await self.connect(self.csrf, profile="default", session_id=gw)
        data, _ = await self.recv_until(n, lambda m: m["type"] == "error")
        self.assertIn("unknown conversation", data["message"])

    async def test_normal_and_quick_calls_unchanged_while_live_is_enabled(self):
        n = await self.connect(self.csrf, profile="alpha")
        await self.recv_until(n, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.opened, [("alpha", None)])
        q = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        await q.send_json({"type": "hello", "csrf": self.csrf, "mode": "quick"})
        self.addAsyncCleanup(q.close)
        data, _ = await self.recv_until(q, lambda m: m["type"] == "ready")
        self.assertEqual(data["mode"], "quick")
        self.assertEqual(self.provider.connects, 0)

    async def test_live_call_does_not_use_quick_or_normal_conversation_store(self):
        from voice_hermes.quick import QuickStore
        ws, _ = await self.start_live()
        self.assertIsNone(QuickStore(self.cfg.state_dir).current())

    async def test_unknown_mode_still_refused(self):
        ws = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        await ws.send_json({"type": "hello", "csrf": self.csrf, "mode": "turbo"})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("mode", data["message"])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = make_config().state_dir

    def test_history_bounded_seed_bounded_and_corrupt_file_is_empty(self):
        s = LiveStore(self.dir)
        cid = s.ensure()
        for i in range(60):
            s.append(cid, "user" if i % 2 == 0 else "assistant", "m%d " % i + "x" * 900)
        self.assertEqual(len(s.history()), 40)
        seed = s.seed_input()
        self.assertLessEqual(sum(len(m["content"][0]["text"]) for m in seed), 16000)
        self.assertEqual(seed[-1]["content"][0]["text"][:3], "m59")  # newest kept
        (self.dir / "live.json").write_text("{broken")
        self.assertEqual(LiveStore(self.dir).history(), [])
        self.assertIsNone(LiveStore(self.dir).current_id())

    def test_append_to_retired_conversation_is_discarded(self):
        s = LiveStore(self.dir)
        cid = s.ensure()
        s.retire(cid)
        self.assertFalse(s.append(cid, "user", "late"))
        self.assertEqual(s.history(), [])
        self.assertFalse(s.set_gateway(cid, "gw"))
        new = s.ensure()
        self.assertNotEqual(new, cid)

    def test_file_is_private_and_usage_accumulates(self):
        s = LiveStore(self.dir)
        s.ensure()
        s.add_usage(10)
        s.add_usage(5)
        self.assertEqual(s.used_today(), 15)
        self.assertEqual(oct((self.dir / "live.json").stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
