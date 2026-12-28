"""Latency regression: bounded TTS prefetch, ordered delivery, prompt cancellation, admission timing event."""
import asyncio, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from voice_hermes.call import VoiceCall
from voice_hermes.config import Config


class Ws:
    closed = False
    def __init__(self): self.out = []
    async def send_json(self, m): self.out.append(("j", m))
    async def send_bytes(self, b): self.out.append(("b", b))


class GateTts:
    """Each synth blocks on its own event; tracks started/active/cancelled deterministically."""
    def __init__(self):
        self.gates, self.started, self.active, self.peak, self.cancelled = {}, [], 0, 0, []
        self.start_ev = asyncio.Event()
    def gate(self, t): return self.gates.setdefault(t, asyncio.Event())
    async def synth(self, text):
        self.started.append(text); self.active += 1; self.peak = max(self.peak, self.active); self.start_ev.set()
        try:
            await self.gate(text).wait(); return text.encode()
        except asyncio.CancelledError:
            self.cancelled.append(text); raise
        finally: self.active -= 1


def mk(tts):
    c = VoiceCall(Ws(), Config(), None, tts)
    c.sess = type("S", (), {"session_id": "s"})()
    return c


async def settle(n=30):
    for _ in range(n): await asyncio.sleep(0)


class T(unittest.IsolatedAsyncioTestCase):
    async def start(self, tts):
        c = mk(tts); c.turn = 1
        c.bg = [asyncio.create_task(c._speaker()), asyncio.create_task(c._sender())]
        return c

    async def stop(self, c):
        c._cancel_synth()
        for t in c.bg: t.cancel()
        await asyncio.gather(*c.bg, *c.synth_tasks, return_exceptions=True)

    def audio(self, c): return [m for k, m in c.ws.out if k == "b"]

    async def test_bounded_prefetch_and_order(self):
        tts = GateTts(); c = await self.start(tts)
        for s in ("a", "b", "c", "d", None): c.tts_q.put_nowait((1, s))
        await settle()
        self.assertEqual(tts.started, ["a", "b"])  # third NOT started: max two outstanding
        self.assertLessEqual(len(c.synth_tasks), 2)
        tts.gate("b").set(); await settle()
        self.assertEqual(self.audio(c), [])  # b done but a (head) still blocks: order preserved
        self.assertEqual(tts.started, ["a", "b"])  # b's buffered audio still holds its slot
        tts.gate("a").set(); await settle()
        self.assertEqual(self.audio(c), [b"a", b"b"])
        self.assertEqual(tts.started, ["a", "b", "c", "d"])
        for t in "cd": tts.gate(t).set()
        await settle()
        self.assertEqual(self.audio(c), [b"a", b"b", b"c", b"d"])
        self.assertEqual([m["seq"] for k, m in c.ws.out if k == "j" and m["type"] == "tts"], [1, 2, 3, 4])
        self.assertEqual(c.ws.out[-1], ("j", {"type": "tts_end", "turn": 1}))
        self.assertLessEqual(tts.peak, 2)
        await self.stop(c)

    async def test_barge_cancels_active_and_queued_and_unblocks_new_turn(self):
        tts = GateTts(); c = await self.start(tts)
        for s in ("a", "b", "c"): c.tts_q.put_nowait((1, s))
        await settle()
        self.assertEqual(tts.active, 2)
        await c.barge(); await settle()
        self.assertEqual(sorted(tts.cancelled), ["a", "b"])  # active synth incl. the one the sender awaits
        self.assertEqual(tts.active, 0)
        self.assertEqual(tts.started, ["a", "b"])  # stale "c" never starts
        self.assertEqual(len(c.synth_tasks), 0)
        # fresh turn's first audio is not blocked by stale synthesis
        c.tts_q.put_nowait((c.turn, "n")); await settle()
        tts.gate("n").set(); await settle()
        self.assertEqual(self.audio(c), [b"n"])
        self.assertFalse([t for t in c.bg if t.done()])  # sender/speaker survived barge
        await self.stop(c)

    async def test_sender_cancellation_is_not_swallowed(self):
        tts = GateTts(); c = await self.start(tts)
        c.tts_q.put_nowait((1, "a")); await settle()
        c.bg[1].cancel()
        await asyncio.gather(c.bg[1], return_exceptions=True)
        self.assertTrue(c.bg[1].cancelled())
        await self.stop(c)

    async def test_cleanup_reaps_everything(self):
        tts = GateTts(); c = await self.start(tts)
        for s in ("a", "b", "c"): c.tts_q.put_nowait((1, s))
        await settle()
        class S:
            async def close(self): pass
        c.sess = S(); c.busy = False
        await c._cleanup(tuple(c.bg))
        self.assertEqual(tts.active, 0)
        self.assertEqual(len(c.synth_tasks), 0)
        self.assertTrue(all(t.done() for t in c.bg))

    async def test_synth_error_reported_and_next_continues(self):
        class Bad(GateTts):
            async def synth(self, text):
                if text == "a": raise RuntimeError("boom")
                return await super().synth(text)
        tts = Bad(); c = await self.start(tts)
        for s in ("a", "b"): c.tts_q.put_nowait((1, s))
        await settle(); tts.gate("b").set(); await settle()
        self.assertTrue(any(k == "j" and m["type"] == "error" for k, m in c.ws.out))
        self.assertEqual(self.audio(c), [b"b"])
        self.assertEqual(len(c.held), 0)
        await self.stop(c)

    async def test_final_short_sentence_timing_is_recorded_without_text(self):
        c = mk(GateTts()); c.turn = 1; c.busy = True
        events = asyncio.Queue()
        class S:
            async def next_event(self): return await events.get()
        c.sess = S()
        with self.assertLogs('voice_hermes.call', level='INFO') as logs:
            pump = asyncio.create_task(c._events())
            events.put_nowait({'type': 'delta', 'text': 'Hello.'})
            events.put_nowait({'type': 'complete', 'text': 'Hello.'})
            await settle()
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        self.assertEqual(sum('first_sentence_ms=' in line for line in logs.output), 1)
        self.assertFalse(any('Hello' in line for line in logs.output))
        self.assertEqual(c.tts_q.get_nowait(), (1, 'Hello.'))

    async def test_stt_timing_has_no_transcript(self):
        c = mk(GateTts()); c.turn = 1
        class S:
            async def transcribe(self, pcm): return 'private fixture words'
            async def submit(self, text, interrupted=False): pass
        c.sess = S()
        with self.assertLogs('voice_hermes.call', level='INFO') as logs:
            await c._process(1, b'fixture', False)
        self.assertTrue(any('stt_ms=' in line for line in logs.output))
        self.assertFalse(any('private fixture' in line for line in logs.output))


if __name__ == "__main__": unittest.main()
