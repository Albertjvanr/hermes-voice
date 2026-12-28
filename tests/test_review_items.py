"""Regression tests for REVIEW_ITEMS 6, 8 and 10 (server side). FIXTURE backends only: no gateway, no inference."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import WSServerHandshakeError

from test_server import Base
from fakes import make_config


async def wait_for(pred, tries=100, step=0.02):
    for _ in range(tries):
        if pred():
            return True
        await asyncio.sleep(step)
    return False


class LogoutRevokesCalls(Base):
    async def test_logout_closes_live_socket_and_backend_session(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        r = await self.http.post(self.base + "/api/logout", headers={"Origin": self.base, "X-CSRF-Token": csrf})
        self.assertEqual(r.status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "signed_out")
        self.assertTrue(await wait_for(lambda: self.backend.sessions[0].closed))
        self.assertEqual(self.backend.sessions[0].interrupts, 0)  # nothing owned: nothing interrupted


class AuthExpiryEndsCalls(Base):
    # ttl >= 1 s: the cookie Max-Age is whole seconds, and the client must still send it at connect time
    cfg_kw = {"session_ttl": 1.5, "auth_check_interval": 0.1, "heartbeat_timeout": 5.0}

    async def test_expiry_during_call_closes_it(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed", timeout=4)
        self.assertEqual(data["reason"], "auth_expired")
        self.assertTrue(await wait_for(lambda: self.backend.sessions[0].closed))


class ConcurrentCallCap(Base):
    cfg_kw = {"max_calls_per_identity": 1}

    async def test_second_concurrent_call_is_refused(self):
        csrf = await self.login()
        ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        with self.assertRaises(WSServerHandshakeError) as cm:
            await self.http.ws_connect(self.base + "/ws/voice", headers={"Origin": self.base})
        self.assertEqual(cm.exception.status, 429)
        await ws.close()
        self.assertTrue(await wait_for(lambda: self.backend.sessions[0].closed))
        ws2 = await self.connect(csrf)  # the slot is released when the first call ends
        await self.recv_until(ws2, lambda m: m["type"] == "ready")


class ConfigGuards(unittest.TestCase):
    def test_insecure_cookie_with_public_origin_is_rejected(self):
        with self.assertRaises(ValueError):
            make_config(secure_cookie=False, extra_origins=("https://voice.example.com",))

    def test_insecure_cookie_with_loopback_origin_is_fine(self):
        make_config(secure_cookie=False, extra_origins=("http://localhost:9999",))

    def test_secure_cookie_with_public_origin_is_fine(self):
        make_config(secure_cookie=True, extra_origins=("https://voice.example.com",))


class SelectedNewConversation(Base):
    async def test_new_conversation_can_be_resumed_by_the_same_sign_in_before_it_is_listed(self):
        csrf = await self.login()
        ws = await self.connect(csrf)  # "New topic"
        ready, _ = await self.recv_until(ws, lambda m: m["type"] == "ready")
        new_id = ready["session_id"]
        self.assertEqual(new_id, "sess-new")
        self.assertNotIn(new_id, [r["id"] for r in await self.backend.list_sessions("alpha")])  # not listed yet
        await ws.close()
        ws = await self.connect(csrf, session_id=new_id)  # End -> Start with the selected id
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        self.assertEqual(self.backend.opened, [("alpha", None), ("alpha", new_id)])

    async def test_arbitrary_unknown_id_is_still_refused(self):
        csrf = await self.login()
        ws = await self.connect(csrf, session_id="sess-zzz")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("unknown conversation", data["message"])
        self.assertEqual(self.backend.opened, [])

    async def test_created_id_is_not_valid_under_another_profile(self):
        csrf = await self.login()
        ws = await self.connect(csrf, profile="alpha")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        await ws.close()
        ws = await self.connect(csrf, profile="beta", session_id="sess-new")
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "error")
        self.assertIn("unknown conversation", data["message"])


class SharedConversationFailsClosed(Base):
    async def test_conflict_ends_call_speaks_nothing_and_interrupts_nothing(self):
        csrf = await self.login()
        ws = await self.connect(csrf, session_id="sess-a1")
        await self.recv_until(ws, lambda m: m["type"] == "ready")
        sess = self.backend.sessions[0]
        await self.speak(ws)
        self.assertTrue(await wait_for(lambda: sess.submits))
        sess.events.put_nowait({"type": "conflict", "message": "another surface started a turn"})
        sess.events.put_nowait({"type": "delta", "text": "Someone else's words. More words follow. "})
        data, got = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "shared_conversation_conflict")
        self.assertTrue(any(m["type"] == "error" for m in got))
        self.assertTrue(await wait_for(lambda: sess.closed))
        self.assertEqual(sess.interrupts, 0)  # an unowned/ambiguous turn is never interrupted
        self.assertEqual(self.tts.spoken, [])


if __name__ == "__main__":
    unittest.main()
