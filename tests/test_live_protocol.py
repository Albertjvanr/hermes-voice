"""Worker ownership under the REAL unified gateway-session contract. The gateway client is a FIXTURE.

Shapes copied from the canonical sources (hermes_cli/gateway_agent.py, gateway/session_controls.py,
gateway/session_events.py, gateway/session_contract.py):
  * prompt.submit receipt = asdict(AdmissionReceipt): {admission_id, ref, sequence, status in
    queued|started|unknown|terminal, outcome, authority_epoch, execution_generation}. A brand-new conversation's
    FIRST submit is routinely ``queued``, and it is OUR admission.
  * Every event frame: params {type, session_id, execution_generation, admission_id, payload}; the stamp is
    top-level. message.delta / message.complete / approval.request carry NO payload.turn_id.
  * prompt.cancel(session_id, admission_id) withdraws exactly one admission; session.interrupt(session_id,
    execution_generation) stops that generation.
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_stdout = sys.stdout
from voice_hermes import worker as W  # noqa: E402  (importing redirects sys.stdout to stderr)

sys.stdout = _stdout

MINE, OTHER = "adm-mine", "adm-other"


def receipt(status="queued", adm=MINE, gen=None):
    return {"admission_id": adm, "ref": {"profile_id": "default", "session_id": "rt1"}, "sequence": 1,
            "status": status, "outcome": None, "authority_epoch": 3, "execution_generation": gen}


def frame(kind, adm=MINE, gen=7, sid="rt1", **payload):
    params = {"type": kind, "session_id": sid, "execution_generation": gen, "payload": payload}
    if adm is not None:
        params["admission_id"] = adm
    return {"method": "event", "params": params}


class FakeClient:
    def __init__(self, rcpt=None):
        self.events: asyncio.Queue = asyncio.Queue()
        self.calls: list = []
        self.receipt = rcpt if rcpt is not None else receipt()

    async def rpc(self, method, **kw):
        self.calls.append((method, kw))
        if method == "prompt.submit":
            return self.receipt
        return {}


class LiveProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent: list = []
        self.admitted: list = []
        orig = W._send

        def fake(obj):
            e = obj.get("event", obj)
            (self.admitted if e.get("type") == "admitted" else self.sent).append(e)
        W._send = fake
        self.addCleanup(lambda: setattr(W, "_send", orig))
        self.w = W.Worker()
        self.client = FakeClient()
        self.w.client, self.w.sid = self.client, "rt1"
        self.pump = asyncio.create_task(self.w.pump())
        self.addAsyncCleanup(self._stop)

    async def _stop(self):
        self.pump.cancel()
        await asyncio.gather(self.pump, return_exceptions=True)

    async def settle(self, n=30):
        for _ in range(n):
            await asyncio.sleep(0)

    async def feed(self, *frames):
        for f in frames:
            self.client.events.put_nowait(f)
        await self.settle()

    async def submit(self):
        await self.w.handle({"cmd": "submit", "text": "hello"})
        await self.settle()

    def types(self):
        return [e["type"] for e in self.sent]

    def calls(self, method):
        return [kw for m, kw in self.client.calls if m == method]

    async def test_queue_activity_is_opt_in_and_separate_from_timing(self):
        await self.w.handle({'cmd':'submit','text':'hello','activity':True})
        await self.settle()
        self.assertEqual(self.sent,[{'type':'activity','code':'queued','turn_id':MINE}])
        self.assertEqual(set(self.admitted[0]),{'type','elapsed_ms'})

    async def test_queued_receipt_is_our_admission_not_a_conflict(self):
        await self.submit()
        self.assertEqual(self.w.admission, MINE)
        self.assertNotIn("conflict", self.types())
        self.assertEqual(self.sent, [])  # nothing spoken yet; waiting for our queued start
        # admission timing is emitted after bind: numeric only, no ids or text
        self.assertEqual(len(self.admitted), 1)
        self.assertEqual(set(self.admitted[0]), {"type", "elapsed_ms"})
        self.assertIsInstance(self.admitted[0]["elapsed_ms"], int)
        self.assertEqual(self.calls("prompt.submit")[0]["voice_turn"], True)

    async def test_queued_own_start_delta_complete_are_received(self):
        await self.submit()
        await self.feed(frame("message.start", gen=7), frame("message.delta", text="voice "),
                        frame("message.delta", text="ready"), frame("message.complete", text="voice ready", status="complete"))
        self.assertEqual(self.types(), ["start", "delta", "delta", "complete"])
        self.assertEqual(self.sent[-1]["text"], "voice ready")
        self.assertIsNone(self.w.admission)

    async def test_unrelated_admission_frames_are_ignored(self):
        await self.submit()
        await self.feed(
            frame("message.start", adm=OTHER, gen=6), frame("message.delta", adm=OTHER, gen=6, text="THEIRS"),
            frame("approval.request", adm=OTHER, gen=6, prompt_id="p-other", command="rm -rf /"),
            frame("message.complete", adm=OTHER, gen=6, text="THEIR END"),
            frame("message.delta", adm=None, text="unstamped"),   # unprovable: dropped
            frame("message.delta", text="mine"),
            frame("message.complete", text="mine done"))
        self.assertEqual(self.types(), ["start", "delta", "complete"])
        self.assertEqual([e["text"] for e in self.sent if e["type"] != "start"], ["mine", "mine done"])
        self.assertNotIn("p-other", self.w._prompts)
        self.assertNotIn("conflict", self.types())

    async def test_other_admission_complete_does_not_end_our_queued_turn(self):
        await self.submit()
        await self.feed(frame("message.complete", adm=OTHER, text="foreign"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.w.admission, MINE)

    async def test_frames_that_beat_the_receipt_are_judged_after_it_binds(self):
        gate = asyncio.Event()
        real = self.client.rpc

        async def slow(method, **kw):
            if method == "prompt.submit":
                await gate.wait()
            return await real(method, **kw)
        self.client.rpc = slow
        await self.w.handle({"cmd": "submit", "text": "hello"})
        await self.feed(frame("message.start", adm=OTHER), frame("message.delta", text="early mine"),
                        frame("message.delta", adm=OTHER, text="early theirs"))
        self.assertEqual(self.sent, [])
        gate.set()
        await self.settle()
        self.assertEqual([e.get("text") for e in self.sent if e["type"] == "delta"], ["early mine"])

    async def test_approval_for_our_admission_only_and_answered_at_its_generation(self):
        await self.submit()
        await self.feed(frame("approval.request", adm=OTHER, gen=2, prompt_id="p-other", command="x"),
                        frame("approval.request", gen=9, prompt_id="p-mine", command="ls", choices=["once", "deny"]))
        self.assertEqual([e["request_id"] for e in self.sent if e["type"] == "approval"], ["p-mine"])
        with self.assertRaises(ValueError):
            await self.w.handle({"cmd": "approve", "request_id": "p-other", "choice": "once"})
        await self.w.handle({"cmd": "approve", "request_id": "p-mine", "choice": "once"})
        self.assertEqual(self.calls("approval.respond"),
                         [{"session_id": "rt1", "execution_generation": 9, "prompt_id": "p-mine", "choice": "once"}])

    async def test_cancel_queued_targets_exactly_our_admission(self):
        await self.submit()
        await self.feed(frame("message.start", adm=OTHER, gen=6))  # someone else is running; we are queued
        await self.w.handle({"cmd": "interrupt"})
        self.assertEqual(self.calls("prompt.cancel"), [{"session_id": "rt1", "admission_id": MINE}])
        self.assertEqual(self.calls("session.interrupt"), [])  # never interrupts the other owner's turn

    async def test_interrupt_started_uses_our_generation_not_the_latest_foreign_one(self):
        await self.submit()
        await self.feed(frame("message.start", gen=7), frame("message.delta", adm=OTHER, gen=99, text="x"))
        await self.w.handle({"cmd": "interrupt"})
        self.assertEqual(self.calls("session.interrupt"), [{"session_id": "rt1", "execution_generation": 7}])
        self.assertEqual(self.calls("prompt.cancel"), [])

    async def test_interrupt_before_receipt_cancels_that_admission_once_bound(self):
        gate = asyncio.Event()
        real = self.client.rpc

        async def slow(method, **kw):
            if method == "prompt.submit":
                await gate.wait()
            return await real(method, **kw)
        self.client.rpc = slow
        await self.w.handle({"cmd": "submit", "text": "hello"})
        await self.settle()
        self.assertEqual(await self.w.handle({"cmd": "interrupt"}), {"pending": True})
        gate.set()
        await self.settle()
        self.assertEqual(self.calls("prompt.cancel"), [{"session_id": "rt1", "admission_id": MINE}])

    async def test_started_receipt_binds_generation(self):
        self.client.receipt = receipt("started", gen=4)
        await self.submit()
        await self.w.handle({"cmd": "interrupt"})
        self.assertEqual(self.calls("session.interrupt"), [{"session_id": "rt1", "execution_generation": 4}])

    async def test_unadmitted_receipts_own_nothing(self):
        for rcpt in ({"voice_stopped": True}, {"status": "queued"}, receipt("terminal"), receipt("unknown"), None):
            self.sent.clear()
            self.client.receipt = rcpt if rcpt is not None else {}
            await self.submit()
            self.assertIn("conflict", self.types(), rcpt)
            self.assertIsNone(self.w.admission)
            self.assertFalse(self.w.awaiting_start)
            self.assertEqual(await self.w.handle({"cmd": "interrupt"}), {"skipped": True})

    async def test_interrupt_never_sent_without_a_turn(self):
        self.assertEqual(await self.w.handle({"cmd": "interrupt"}), {"skipped": True})
        self.assertEqual(self.client.calls, [])

    async def test_cannot_submit_while_ours_is_unfinished_and_can_after(self):
        await self.submit()
        with self.assertRaises(RuntimeError):
            await self.w.handle({"cmd": "submit", "text": "again"})
        await self.feed(frame("message.complete", text="ok"))
        self.client.receipt = receipt(adm="adm-2")
        await self.submit()
        self.assertEqual(self.w.admission, "adm-2")

    async def test_error_for_our_admission_ends_turn_foreign_error_ignored(self):
        await self.submit()
        await self.feed(frame("error", adm=OTHER, message="theirs"))
        self.assertEqual(self.sent, [])
        await self.feed(frame("error", message="boom"))
        self.assertEqual(self.types(), ["error"])
        self.assertIsNone(self.w.admission)

    async def test_rpc_failure_releases_the_claim(self):
        async def boom(method, **kw):
            raise RuntimeError("gateway said no")
        self.client.rpc = boom
        await self.submit()
        self.assertFalse(self.w.awaiting_start)
        self.assertIn("error", self.types())

    async def test_other_session_frames_ignored(self):
        await self.submit()
        await self.feed(frame("message.delta", sid="rt-other", text="x"))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
