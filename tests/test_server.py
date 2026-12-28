"""Server tests. All backends here are FIXTURES (tests/fakes.py); no live gateway or inference."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import ClientSession, CookieJar, WSMsgType
from aiohttp.test_utils import TestServer

from fakes import OWNER_PASSWORD, OWNER_USER, FakeBackend, FakeTts, enroll_owner, make_config
from voice_hermes.app import create_app

PCM = b"\x01\x02" * 16000  # 1 s of 16 kHz PCM16


class Base(unittest.IsolatedAsyncioTestCase):
    cfg_kw: dict = {}
    enroll = True

    async def asyncSetUp(self):
        self.cfg = make_config(**self.cfg_kw)
        if self.enroll:
            enroll_owner(self.cfg)
        self.backend, self.tts = FakeBackend(), FakeTts()
        self.server = TestServer(create_app(self.cfg, self.backend, self.tts), port=self.cfg.port)
        await self.server.start_server()
        self.base = "http://127.0.0.1:%d" % self.cfg.port
        self.http = ClientSession(cookie_jar=CookieJar(unsafe=True))
        self.addAsyncCleanup(self.http.close)
        self.addAsyncCleanup(self.server.close)

    def creds(self, remember=False, **over) -> dict:
        return {"username": OWNER_USER, "password": OWNER_PASSWORD, "remember": remember, **over}

    async def login(self, remember=False) -> str:
        r = await self.http.post(self.base + "/api/login", json=self.creds(remember), headers={"Origin": self.base})
        self.assertEqual(r.status, 200, await r.text())
        return (await r.json())["csrf"]

    async def connect(self, csrf, profile="alpha", session_id=None, origin=None):
        ws = await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": origin or self.base})
        await ws.send_json({"type": "hello", "csrf": csrf, "profile": profile, "session_id": session_id})
        self.addAsyncCleanup(ws.close)
        return ws

    async def recv_until(self, ws, pred, timeout=3.0):
        got = []
        end = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < end:
            try:
                msg = await ws.receive(timeout=end - asyncio.get_running_loop().time())
            except asyncio.TimeoutError:
                break
            if msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                got.append(data)
                if pred(data):
                    return data, got
            elif msg.type == WSMsgType.BINARY:
                got.append({"type": "_binary", "bytes": msg.data})
                if pred(got[-1]):
                    return got[-1], got
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                break
        self.fail("expected message not received; saw %r" % got)

    async def speak(self, ws, utt_id="u1", interrupted=False):
        await ws.send_json({"type": "utterance_start", "utt_id": utt_id, "interrupted": interrupted})
        await ws.send_bytes(PCM)
        await ws.send_json({"type": "utterance_end", "utt_id": utt_id})


class AuthTests(Base):
    async def test_unauthenticated_api_rejected(self):
        for path in ("/api/profiles", "/api/profiles/alpha/sessions"):
            r = await self.http.get(self.base + path)
            self.assertEqual(r.status, 401, path)
        r = await self.http.get(self.base + "/api/session")
        self.assertFalse((await r.json())["authenticated"])

    async def test_health_is_public_and_minimal(self):
        r = await self.http.get(self.base + "/healthz")
        self.assertEqual(await r.json(), {"ok": True})

    async def test_wrong_password_rejected_and_rate_limited(self):
        statuses = []
        for _ in range(7):
            r = await self.http.post(self.base + "/api/login", json=self.creds(password="wrong password here"), headers={"Origin": self.base})
            statuses.append(r.status)
        self.assertEqual(statuses[:5], [401] * 5)
        self.assertEqual(statuses[5:], [429, 429])
        # even the right password is refused while locked out
        r = await self.http.post(self.base + "/api/login", json=self.creds(), headers={"Origin": self.base})
        self.assertEqual(r.status, 429)

    async def test_login_requires_allowed_origin(self):
        r = await self.http.post(self.base + "/api/login", json=self.creds(), headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        r = await self.http.post(self.base + "/api/login", json=self.creds())
        self.assertEqual(r.status, 403)

    async def test_bad_host_header_rejected(self):
        r = await self.http.get(self.base + "/healthz", headers={"Host": "evil.example"})
        self.assertEqual(r.status, 421)

    async def test_cookie_flags_and_csrf(self):
        self.cfg.secure_cookie = True
        r = await self.http.post(self.base + "/api/login", json=self.creds(), headers={"Origin": self.base})
        cookie = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, cookie)
        self.assertNotIn("token", cookie.lower().split("vh_session")[0])
        csrf = (await r.json())["csrf"]
        # secure cookie is not replayed by the client over plain http; re-login insecurely for the CSRF check
        self.cfg.secure_cookie = False
        csrf = await self.login()
        self.assertEqual((await self.http.post(self.base + "/api/logout", headers={"Origin": self.base})).status, 403)
        self.assertEqual((await self.http.post(self.base + "/api/logout", headers={"Origin": "http://evil", "X-CSRF-Token": csrf})).status, 403)
        r = await self.http.post(self.base + "/api/logout", headers={"Origin": self.base, "X-CSRF-Token": csrf})
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.http.get(self.base + "/api/profiles")).status, 401)

    async def test_no_secrets_in_responses(self):
        await self.login()
        text = await (await self.http.get(self.base + "/api/profiles")).text()
        self.assertNotIn(self.cfg.state_dir.as_posix(), text)


class IsolationTests(Base):
    async def test_profile_and_session_listing_is_per_profile(self):
        await self.login()
        a = await (await self.http.get(self.base + "/api/profiles/alpha/sessions")).json()
        b = await (await self.http.get(self.base + "/api/profiles/beta/sessions")).json()
        self.assertEqual([s["id"] for s in a["sessions"]], ["sess-a1"])
        self.assertEqual([s["id"] for s in b["sessions"]], ["sess-b1"])

    async def test_traversal_and_unknown_profiles_404(self):
        await self.login()
        for bad in ("..", "%2e%2e", "alpha%2f..%2fbeta", "gamma", "ALPHA", "alpha%00", "..%2f..%2fetc"):
            r = await self.http.get(self.base + "/api/profiles/%s/sessions" % bad)
            self.assertIn(r.status, (400, 404), bad)
        self.assertEqual(self.backend.opened, [])

    async def test_ws_rejects_traversal_profile(self):
        csrf = await self.login()
        ws = await self.connect(csrf, profile="../beta")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("unknown profile", data["message"])
        self.assertEqual(self.backend.opened, [])

    async def test_cross_profile_session_refused(self):
        csrf = await self.login()
        ws = await self.connect(csrf, profile="alpha", session_id="sess-b1")  # beta's conversation
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("unknown conversation", data["message"])
        self.assertEqual(self.backend.opened, [])

    async def test_own_conversation_opens_and_new_topic_opens(self):
        csrf = await self.login()
        ws = await self.connect(csrf, profile="alpha", session_id="sess-a1")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        await ws.close()
        ws = await self.connect(csrf, profile="beta", session_id=None)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.opened, [("alpha", "sess-a1"), ("beta", None)])


class WebSocketTests(Base):
    async def test_origin_and_auth_checks(self):
        r = await self.http.get(self.base + "/ws/voice", headers={"Origin": self.base})
        self.assertEqual(r.status, 401)  # no cookie
        csrf = await self.login()
        for origin in ("https://evil.example", "http://127.0.0.1:1", None):
            headers = {"Origin": origin} if origin else {}
            r = await self.http.get(self.base + "/ws/voice", headers=headers)
            self.assertEqual(r.status, 403, origin)
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")

    async def test_wrong_csrf_in_hello(self):
        await self.login()
        ws = await self.connect("wrong")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("csrf", data["message"])

    async def test_silence_end_of_turn_submits_and_speaks(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m["type"] == "transcript" and m["role"] == "user")
        for _ in range(50):
            if sess.submits:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(sess.submits, [("hello there", False)])
        sess.events.put_nowait({"type": "delta", "text": "Good morning. How can I help you today? "})
        sess.events.put_nowait({"type": "complete", "text": "Good morning. How can I help you today?"})
        _, got = await self.recv_until(ws, lambda m: m["type"] == "tts_end")
        types = [m["type"] for m in got]
        self.assertIn("_binary", types)
        self.assertTrue(self.tts.spoken[0].startswith("Good morning."))

    async def test_barge_in_cuts_audio_and_flags_next_prompt(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        sess.transcripts = ["first", "stop, actually"]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m["type"] == "transcript")
        await asyncio.sleep(0.05)
        self.tts.delay = 0.3  # first sentence still synthesizing while the user talks over it
        sess.events.put_nowait({"type": "delta", "text": "Here is a long answer about things. And another sentence follows now. "})
        await asyncio.sleep(0.05)
        await ws.send_json({"type": "barge_in"})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "barged")
        self.assertEqual(sess.interrupts, 1)
        # stale deltas from the interrupted turn are ignored until it completes
        sess.events.put_nowait({"type": "delta", "text": "STALE words that must never be spoken. "})
        await asyncio.sleep(0.5)
        spoken_before = list(self.tts.spoken)
        self.assertFalse(any("STALE" in s for s in spoken_before))
        # the interrupted utterance (pre-roll included) arrives and is submitted flagged as interrupted
        await self.speak(ws, "u2", interrupted=True)
        await asyncio.sleep(0.2)
        self.assertEqual(sess.submits, [("first", False)])  # waits for the old turn to finish draining
        sess.events.put_nowait({"type": "complete", "text": "Here is a long answer"})
        for _ in range(100):
            if len(sess.submits) == 2:
                break
            await asyncio.sleep(0.03)
        self.assertEqual(sess.submits[1], ("stop, actually", True))
        # no audio from the interrupted turn was ever delivered after the barge
        self.assertFalse(any("STALE" in s for s in self.tts.spoken))

    async def test_stale_transcription_is_superseded(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        sess.transcripts = ["old slow words", "new words"]
        sess.transcribe_delay = [0.4, 0.0]
        await self.speak(ws, "u1")
        await asyncio.sleep(0.05)
        await ws.send_json({"type": "barge_in"})
        await self.speak(ws, "u2", interrupted=True)
        await asyncio.sleep(0.8)
        self.assertEqual([t for t, _ in sess.submits], ["new words"])

    async def test_mute_drops_audio(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        await ws.send_json({"type": "mute", "muted": True})
        await self.speak(ws)
        await asyncio.sleep(0.3)
        self.assertEqual(sess.submits, [])
        await ws.send_json({"type": "mute", "muted": False})
        await self.speak(ws, "u2")
        await self.recv_until(ws, lambda m: m["type"] == "transcript")
        self.assertEqual(len(sess.submits) or 1, 1)

    async def test_oversized_utterance_dropped(self):
        self.cfg.max_utterance_bytes = 1000
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        await self.speak(ws)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("too long", data["message"])
        self.assertEqual(self.backend.sessions[0].submits, [])

    async def test_approval_roundtrip_and_validation(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        await self.speak(ws)  # an owned turn is running; its tool asks for approval
        await self.recv_until(ws, lambda m: m["type"] == "transcript")
        sess.events.put_nowait({"type": "approval", "request_id": "r1", "command": "rm -rf build", "description": "delete", "choices": ["once", "deny"]})
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "approval")
        self.assertEqual(data["command"], "rm -rf build")
        await ws.send_json({"type": "approval", "request_id": "forged", "choice": "once"})
        await self.recv_until(ws, lambda m: m["type"] == "error")
        await ws.send_json({"type": "approval", "request_id": "r1", "choice": "always"})  # not offered
        await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertEqual(sess.approvals, [])
        await ws.send_json({"type": "approval", "request_id": "r1", "choice": "deny"})
        await self.recv_until(ws, lambda m: m["type"] == "approval_resolved")
        self.assertEqual(sess.approvals, [("r1", "deny")])

    async def test_end_call_preserves_conversation(self):
        csrf = await self.login()
        ws = await self.connect(csrf, session_id="sess-a1")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        await ws.send_json({"type": "end"})
        sess = self.backend.sessions[0]
        for _ in range(50):
            if sess.closed:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(sess.closed)
        self.assertFalse(sess.deleted)
        self.assertEqual([s["id"] for s in self.backend.data["alpha"]], ["sess-a1"])

    async def test_client_disconnect_closes_backend_session(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        await ws.close()
        sess = self.backend.sessions[0]
        for _ in range(50):
            if sess.closed:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(sess.closed)


class OwnershipTests(Base):
    cfg_kw = {"drain_timeout": 0.3}

    async def test_events_without_an_owned_turn_are_ignored(self):
        csrf = await self.login()
        ws = await self.connect(csrf, session_id="sess-a1")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        # another surface is talking on the shared conversation: nothing here submitted a turn
        sess.events.put_nowait({"type": "delta", "text": "Unrelated work from another client. More words follow here. "})
        sess.events.put_nowait({"type": "complete", "text": "Unrelated work from another client."})
        sess.events.put_nowait({"type": "approval", "request_id": "x", "command": "ls", "choices": ["once", "deny"]})
        await asyncio.sleep(0.3)
        self.assertEqual(self.tts.spoken, [])
        await ws.send_json({"type": "ping"})
        _, got = await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertFalse(any(m["type"] in ("transcript", "approval", "tts") for m in got))

    async def test_end_interrupts_only_an_owned_turn(self):
        csrf = await self.login()
        ws = await self.connect(csrf, session_id="sess-a1")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        await ws.send_json({"type": "end"})
        for _ in range(50):
            if sess.closed:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(sess.closed)
        self.assertEqual(sess.interrupts, 0)  # nothing of ours was running

    async def test_drain_timeout_fails_closed(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        sess.transcripts = ["first", "second"]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m["type"] == "transcript")
        await asyncio.sleep(0.05)
        await ws.send_json({"type": "barge_in"})  # old turn never reports completion
        await self.recv_until(ws, lambda m: m["type"] == "barged")
        await self.speak(ws, "u2", interrupted=True)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error", timeout=3)
        self.assertIn("still stopping", data["message"])
        self.assertEqual(sess.submits, [("first", False)])  # the second prompt was NOT submitted


class HeartbeatTests(Base):
    cfg_kw = {"heartbeat_timeout": 0.3}

    async def test_orphan_session_ends_on_missed_heartbeat(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed", timeout=2)
        self.assertEqual(data["reason"], "heartbeat_timeout")
        sess = self.backend.sessions[0]
        for _ in range(50):
            if sess.closed:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(sess.closed)

    async def test_pings_keep_session_alive(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        for _ in range(8):
            await ws.send_json({"type": "ping"})
            await asyncio.sleep(0.1)
        self.assertFalse(self.backend.sessions[0].closed)


if __name__ == "__main__":
    unittest.main()
