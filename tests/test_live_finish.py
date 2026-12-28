"""GPT-Live finish-work tests (server side): bounded Hermes persona/memory context, the voice-live delegation surface,
barge-in instructions, and cleanup correctness. Every provider/backend here is a PROTOCOL FIXTURE: none of this proves the
real GPT-Live service accepts these events. No network, no paid call, no real worker or gateway is started."""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_live import SECRET, FakeConn, FakeProvider, LiveBase  # noqa: E402
from voice_hermes import live as live_mod  # noqa: E402
from voice_hermes import livecontext as lc  # noqa: E402
from voice_hermes.live import LiveStore, ProviderError  # noqa: E402

PERSONA = "PERSONA_SENTINEL_ALPHA"
MEM = "MEMORY_SENTINEL_BETA"
USER = "USERPROFILE_SENTINEL_GAMMA"
FAKE_KEY = 'sk-' + 'X' * 40  # synthetic redaction fixture, never a provider credential


def sections(**kw):
    base = {"persona": PERSONA + " You are Hermes.", "memory": MEM, "user": USER}
    base.update(kw)
    return {"sections": base, "unavailable": []}


def appends(conn, kind="instructions"):
    return [e for e in conn.sent if e["type"] == "session.%s.append" % kind]


# ---- the pure composer ------------------------------------------------------------------------------------------------
class ComposeTests(unittest.TestCase):
    def test_sections_are_ordered_bounded_and_truncation_is_truthful(self):
        text, meta = lc.compose_context({"sections": {"persona": "p" * 50000, "memory": "m" * 50000, "user": "u" * 50000,
                                                       "provider": "v" * 50000}, "unavailable": []})
        self.assertLessEqual(len(text.encode()), lc.MAX_CONTEXT_BYTES)
        self.assertTrue(meta["truncated"])
        self.assertIn("truncated", text)
        self.assertIn("delegate", text.lower())  # omitted facts are reached through Hermes, never guessed
        self.assertLess(text.index("p"), text.index("m"))

    def test_small_context_is_untruncated_and_says_it_is_a_snapshot(self):
        text, meta = lc.compose_context(sections())
        self.assertFalse(meta["truncated"])
        for needle in (PERSONA, MEM, USER):
            self.assertIn(needle, text)
        self.assertIn("snapshot", text.lower())

    def test_unavailable_context_is_stated_not_hidden(self):
        text, meta = lc.compose_context({"sections": {}, "unavailable": ["persona", "memory"]})
        self.assertIn("unavailable", text.lower())
        self.assertEqual(meta["unavailable"], ["persona", "memory"])

    def test_secrets_are_redacted_even_if_the_reader_missed_them(self):
        text, _ = lc.compose_context(sections(memory="note: api_key = %s and Bearer abcdefghijklmnopqrstuv12345" % FAKE_KEY),
                                     secrets=(SECRET,))
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn("abcdefghijklmnopqrstuv12345", text)
        t2, _ = lc.compose_context(sections(user="my provider key is %s ok" % SECRET), secrets=(SECRET,))
        self.assertNotIn(SECRET, t2)

    def test_non_string_or_hostile_sections_are_ignored(self):
        text, _ = lc.compose_context({"sections": {"persona": 5, "memory": None, "evil": "EVIL_SECTION", "user": USER}})
        self.assertNotIn("EVIL_SECTION", text)
        self.assertIn(USER, text)
        self.assertEqual(lc.compose_context("garbage")[0].count(PERSONA), 0)

    def test_refresh_text_is_bounded_and_only_recall_memory_user(self):
        chunks = lc.compose_refresh(sections(recall="RECALL_SENTINEL " + "r" * 9000))
        self.assertTrue(0 < len(chunks) <= lc.MAX_REFRESH_CHUNKS)
        self.assertTrue(all(len(c.encode()) <= lc.APPEND_MAX_BYTES for c in chunks))
        self.assertIn("RECALL_SENTINEL", chunks[0])  # recall first
        self.assertNotIn(PERSONA, "".join(chunks))  # persona never changes mid-call
        self.assertEqual(lc.compose_refresh({"sections": {"persona": "x"}}), [])


class BoundTests(unittest.TestCase):
    def test_split_bytes_is_unicode_safe_and_bounded(self):
        for ch in ("a", "é", "日", "😀"):
            chunks = lc.split_bytes((ch * 40 + " ") * 80, 500, 4)
            self.assertTrue(0 < len(chunks) <= 4)
            for c in chunks:
                self.assertLessEqual(len(c.encode()), 500)
                c.encode("utf-8")  # no broken characters
            self.assertTrue(chunks[-1].endswith("[truncated]"))
        self.assertEqual(lc.split_bytes("short", 500, 1), ["short"])
        self.assertEqual(lc.split_bytes("   ", 500, 1), [])

    def test_unicode_context_and_refresh_are_byte_bounded(self):
        big = "日本語😀" * 30000
        text, _ = lc.compose_context({"sections": {"persona": big, "memory": big, "user": big, "provider": big}})
        self.assertLessEqual(len(text.encode()), lc.MAX_CONTEXT_BYTES)
        self.assertLessEqual(len((live_mod.INSTRUCTIONS + "\n\n" + text).encode()), lc.MAX_INSTRUCTION_BYTES)
        for c in lc.compose_refresh({"sections": {"recall": big, "user": big, "memory": big}}):
            self.assertLessEqual(len(c.encode()), 500)

    def test_persona_is_trusted_and_other_notes_informational_and_delegation_covers_durable_facts(self):
        text, _ = lc.compose_context(sections())
        self.assertIn("authored identity", text)
        self.assertNotIn("Treat it as data", text)
        self.assertIn("informational", text)
        low = (live_mod.INSTRUCTIONS + text).lower()
        for needle in ("preference", "decision", "correction", "durable personal fact"):
            self.assertIn(needle, low)


# ---- startup context --------------------------------------------------------------------------------------------------
class ContextStartupTests(LiveBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend.live_context_result = sections()

    def start_event(self):
        return next(e for e in self.provider.conn.sent if e["type"] == "session.start")

    async def test_startup_instructions_carry_bounded_context_before_the_session_starts(self):
        ws, _ = await self.start_live()
        instr = self.start_event()["session"]["instructions"]
        self.assertTrue(instr.startswith(live_mod.INSTRUCTIONS))
        for needle in (PERSONA, MEM, USER):
            self.assertIn(needle, instr)
        self.assertLessEqual(len(instr.encode()), lc.MAX_INSTRUCTION_BYTES)
        self.assertEqual(self.backend.live_context_calls, [None])
        self.assertEqual(self.backend.live_opened, [])  # reading context never opens a delegation session

    async def test_oversized_context_is_cut_and_says_so(self):
        self.backend.live_context_result = sections(persona="p" * 90000, memory="m" * 90000)
        ws, _ = await self.start_live()
        instr = self.start_event()["session"]["instructions"]
        self.assertLessEqual(len(instr.encode()), lc.MAX_INSTRUCTION_BYTES)
        self.assertIn("truncated", instr)

    async def test_no_secret_or_context_reaches_the_browser_and_no_key_reaches_the_provider_payload(self):
        self.backend.live_context_result = sections(memory="api_key = %s" % FAKE_KEY, user="token: %s" % SECRET)
        ws, _ = await self.start_live()
        self.say_user("hello there")
        self.push({"type": "session.output_transcript.delta", "delta": "Hi."})
        got = []
        await self.recv_until(ws, lambda m: got.append(m) or (m["type"] == "live_transcript" and m["role"] == "assistant"))
        blob = json.dumps(got)
        for needle in (PERSONA, MEM, USER, FAKE_KEY, SECRET):
            self.assertNotIn(needle, blob)
        sent = json.dumps(self.provider.conn.sent)
        self.assertNotIn(FAKE_KEY, sent)
        self.assertNotIn(SECRET, sent)  # the provider credential is a header, never context
        st = await (await self.http.get(self.base + "/api/live")).json()
        self.assertNotIn(PERSONA, json.dumps(st))

    async def test_context_failure_still_starts_with_an_honest_note_and_no_raw_text(self):
        self.backend.live_context_error = "RAW worker traceback sk-leak"
        ws, _ = await self.start_live()
        instr = self.start_event()["session"]["instructions"]
        self.assertIn("unavailable", instr.lower())
        self.assertNotIn("RAW", instr)
        notice, _ = await self.recv_until(ws, lambda m: m["type"] == "notice")
        self.assertNotIn("RAW", json.dumps(notice))

    async def test_slow_context_read_is_bounded_and_does_not_block_start_forever(self):
        self.cfg.live_context_timeout = 0.2
        self.backend.live_context_gate = asyncio.Event()  # never opens
        ws, _ = await self.start_live()
        self.assertIn("unavailable", self.start_event()["session"]["instructions"].lower())

    async def test_clear_during_context_read_never_contacts_the_provider(self):
        self.backend.live_context_gate = asyncio.Event()
        ws = await self.live_ws()
        await self.until(lambda: self.backend.live_context_calls)
        r = await self.clear()
        self.assertEqual(r.status, 200)
        data, _ = await self.recv_until(ws, lambda m: m["type"] == "closed")
        self.assertEqual(data["reason"], "live_cleared")
        self.assertEqual(self.provider.connects, 0)
        await self.until(lambda: not self.server.app["live_calls"])

    async def test_resumed_history_supplies_the_recall_query(self):
        store = LiveStore(self.cfg.state_dir)
        conv = store.ensure()
        store.append(conv, "user", "move my dentist visit")
        store.append(conv, "assistant", "To Thursday?")
        await self.start_live()
        self.assertEqual(self.backend.live_context_calls, ["move my dentist visit"])


# ---- voice-live delegation surface + refresh --------------------------------------------------------------------------
class DelegationSurfaceTests(LiveBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend.live_context_result = sections()

    async def delegated(self, ws, said="what did I tell you about Masha"):
        self.say_user(said)
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        return self.backend.sessions[-1]

    async def test_submit_carries_spoken_context_as_voice_context_not_in_the_prompt_text(self):
        ws, _ = await self.start_live()
        self.say_user("hi")
        self.push({"type": "session.output_transcript.delta", "delta": "Hello, how can I help?"})
        await self.until(lambda: len(self.provider.conn.q._queue) == 0)
        sess = await self.delegated(ws, "what's on my calendar")
        text, _ = sess.submits[0]
        self.assertEqual(text, "what's on my calendar")  # the user's own utterance, no wrapper
        self.assertNotIn("Recent spoken context", text)
        ctx = sess.contexts[0]
        self.assertIn("Hello, how can I help?", ctx)
        self.assertLessEqual(len(ctx), 6000)

    async def test_refresh_after_delegation_appends_recall_once_and_is_bounded(self):
        ws, _ = await self.start_live()
        sess = await self.delegated(ws)
        self.backend.live_context_result = sections(recall="RECALL_SENTINEL Masha likes tea. " + "r" * 9000)
        sess.events.put_nowait({"type": "complete", "text": "You said she likes tea."})
        await self.until(lambda: appends(self.provider.conn, "thinking"))
        ev = appends(self.provider.conn, "thinking")[0]
        self.assertIn("RECALL_SENTINEL", ev["content"])
        self.assertIsNone(ev["delegation_id"])  # documented: required key, null = session-wide
        self.assertEqual(appends(self.provider.conn, "instructions"), [])  # facts are not behaviour instructions
        for e in appends(self.provider.conn, "thinking"):
            self.assertLessEqual(len(e["content"].encode()), 500)
        self.assertNotIn(PERSONA, ev["content"])
        self.assertEqual(self.backend.live_context_calls[-1], "what did I tell you about Masha")
        self.assertTrue(any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))

    async def test_identical_refresh_is_not_resent(self):
        ws, _ = await self.start_live()
        sess = await self.delegated(ws)
        self.backend.live_context_result = sections(recall="RECALL_SENTINEL one")
        sess.events.put_nowait({"type": "complete", "text": "Done."})
        await self.until(lambda: appends(self.provider.conn, "thinking"))
        n_first = len(appends(self.provider.conn, "thinking"))
        self.say_user("and again")
        self.delegate("item_two")
        await self.until(lambda: len(sess.submits) == 2)
        sess.events.put_nowait({"type": "complete", "text": "Done again."})
        await self.until(lambda: len([e for e in self.provider.conn.sent if e["type"] == "session.commentary.append"]) == 2)
        await asyncio.sleep(0.1)
        self.assertEqual(len(appends(self.provider.conn, "thinking")), n_first)

    async def test_every_append_has_the_documented_fields_and_stays_within_500_bytes_in_any_language(self):
        ws, _ = await self.start_live()
        sess = await self.delegated(ws)
        self.backend.live_context_result = sections(recall="日本語の記憶😀" * 400, user="é" * 4000, memory="m" * 4000)
        sess.events.put_nowait({"type": "complete", "text": "結果です。" * 2000})
        await self.until(lambda: appends(self.provider.conn, "thinking") and appends(self.provider.conn, "commentary"))
        await asyncio.sleep(0.2)
        events = [e for e in self.provider.conn.sent if e["type"].startswith("session.") and e["type"].endswith(".append")
                  and e["type"] != "session.input_audio.append"]
        self.assertTrue(events)
        for e in events:
            self.assertIn("delegation_id", e, e["type"])
            self.assertIsInstance(e["content"], str)
            self.assertLessEqual(len(e["content"].encode()), 500, e["type"])
            e["content"].encode("utf-8")
        comm = [e for e in events if e["type"] == "session.commentary.append"]
        self.assertTrue(all(e["delegation_id"] == "item_deleg1" or e["delegation_id"] for e in comm))
        self.assertTrue(1 < len(comm) <= 8)  # a long result is split, in order, not dropped to a bare prefix
        self.assertLessEqual(sum(len(e["content"].encode()) for e in comm), self.cfg.live_result_chars)
        think = [e for e in events if e["type"] == "session.thinking.append"]
        self.assertTrue(think and all(e["delegation_id"] is None for e in think))
        self.assertLessEqual(len(think), lc.MAX_REFRESH_CHUNKS)
        self.assertFalse([e for e in events if e["type"] == "session.instructions.append"])

    async def test_knowledge_snapshots_go_only_to_the_provider_not_to_client_status_or_logs(self):
        self.backend.live_context_result = sections(recall="PRIVATE_RECALL_VALUE")
        with self.assertLogs("voice_hermes.live", level="DEBUG") as logs:
            logging_ok = logging.getLogger("voice_hermes.live")
            logging_ok.debug("probe")
            ws, _ = await self.start_live()
            sess = await self.delegated(ws)
            sess.events.put_nowait({"type": "complete", "text": "Done."})
            await self.until(lambda: appends(self.provider.conn, "commentary"))
        self.assertNotIn(PERSONA, "\n".join(logs.output))
        self.assertNotIn("PRIVATE_RECALL_VALUE", "\n".join(logs.output))

    async def test_failed_refresh_never_blocks_the_spoken_result(self):
        ws, _ = await self.start_live()
        sess = await self.delegated(ws)
        self.backend.live_context_error = "boom"
        sess.events.put_nowait({"type": "complete", "text": "Result stands."})
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        self.assertEqual(appends(self.provider.conn, "thinking"), [])


# ---- barge-in: stop playback is not cancel backend work ----------------------------------------------------------------
class BargeInTests(LiveBase):
    async def test_barge_in_tells_the_voice_to_stop_speaking_and_never_cancels_backend_work(self):
        ws, _ = await self.start_live()
        self.say_user("run the long report")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        sess = self.backend.sessions[-1]
        await ws.send_json({"type": "barge_in"})
        await self.until(lambda: appends(self.provider.conn))
        ev = appends(self.provider.conn)[0]
        content = ev["content"]
        self.assertIn("delegation_id", ev)  # documented required field
        self.assertIsNone(ev["delegation_id"])
        self.assertLessEqual(len(content.encode()), 500)
        self.assertIn("stop speaking", content.lower())
        self.assertIn("not cancel", content.lower())  # work in progress continues unless the user asks otherwise
        await asyncio.sleep(0.1)
        self.assertEqual(sess.interrupts, 0)
        self.assertFalse(sess.closed)

    async def test_barge_in_is_rate_limited_and_server_authored(self):
        self.cfg.live_barge_interval = 5.0
        ws, _ = await self.start_live()
        await ws.send_json({"type": "barge_in", "text": "INJECTED_BY_BROWSER", "content": "INJECTED"})
        await ws.send_json({"type": "barge_in"})
        await ws.send_json({"type": "barge_in"})
        await ws.send_json({"type": "ping"})
        await self.recv_until(ws, lambda m: m["type"] == "pong")
        self.assertEqual(len(appends(self.provider.conn)), 1)
        self.assertNotIn("INJECTED", json.dumps(self.provider.conn.sent))

    async def test_barge_in_total_per_call_is_bounded(self):
        self.cfg.live_barge_interval = 0.0
        with mock.patch.object(live_mod, "MAX_BARGE_INS_PER_CALL", 3):
            ws, _ = await self.start_live()
            for _ in range(8):
                await ws.send_json({"type": "barge_in"})
            await ws.send_json({"type": "ping"})
            await self.recv_until(ws, lambda m: m["type"] == "pong")
            self.assertEqual(len(appends(self.provider.conn)), 3)


# ---- cleanup correctness -------------------------------------------------------------------------------------------
class CleanupTests(LiveBase):
    cfg_kw = {**LiveBase.cfg_kw, "live_close_timeout": 0.6}

    def capture_calls(self):
        calls = []
        orig = live_mod.LiveCall.run

        async def run(call):
            calls.append(call)
            return await orig(call)
        p = mock.patch.object(live_mod.LiveCall, "run", run)
        p.start()
        self.addCleanup(p.stop)
        return calls

    async def test_cancelled_handler_keeps_the_concurrency_slot_until_cleanup_finished(self):
        self.provider.confirm_close = False  # cleanup has to wait out the close timeout
        calls = []
        orig = live_mod.LiveCall.run

        async def run(call):
            calls.append(call)
            t = asyncio.ensure_future(orig(call))
            await asyncio.sleep(0.25)
            t.cancel()
            await t  # the handler's own task is cancelled while the call still owns a provider session
        with mock.patch.object(live_mod.LiveCall, "run", run):
            ws = await self.live_ws()
            await self.recv_until(ws, lambda m: m["type"] == "ready")
            await self.until(lambda: calls and calls[0].abort is not None)
            await asyncio.sleep(0.4)
            self.assertFalse(calls[0].cleaned.is_set())
            self.assertEqual(len(self.server.app["live_calls"]), 1)  # slot still held
            ws2 = await self.live_ws()
            data, _ = await self.recv_until(ws2, lambda m: m["type"] == "closed")
            self.assertEqual(data["code"], "live_busy")
            gc.collect()
            await asyncio.wait_for(calls[0].cleaned.wait(), 5)
            await self.until(lambda: not self.server.app["live_calls"])
        self.assertIn("session.close", self.provider.conn.types())
        self.assertTrue(self.provider.conn.closed)

    async def test_cleanup_runs_to_completion_without_anyone_holding_the_call(self):
        calls = []
        orig = live_mod.LiveCall.run

        async def run(call):
            calls.append(call)
            t = asyncio.ensure_future(orig(call))
            await asyncio.sleep(0.2)
            t.cancel()
            await t
        with mock.patch.object(live_mod.LiveCall, "run", run):
            ws = await self.live_ws()
            await self.recv_until(ws, lambda m: m["type"] == "ready")
            await self.until(lambda: calls)
            c = calls[0]
            await asyncio.sleep(0.3)
            gc.collect()
            await asyncio.wait_for(c.cleaned.wait(), 5)
        self.assertEqual(c.tasks, set())
        self.assertTrue(self.provider.conn.closed)

    async def test_created_gateway_id_is_retired_even_if_the_open_never_resolves_to_a_session(self):
        self.backend.live_created_id = "gw-created-before-failure"
        self.backend.live_open_fail_after_created = "worker died after creating"
        ws, _ = await self.start_live()
        self.say_user("do something")
        self.delegate()
        await self.until(lambda: any(e["type"] == "session.commentary.append" for e in self.provider.conn.sent))
        store = LiveStore(self.cfg.state_dir)
        self.assertTrue(store.is_live_gateway("gw-created-before-failure"))
        self.assertIsNone(store.gateway_id())  # but it is not adopted as the conversation's session

    async def test_a_hung_backend_close_cannot_hold_cleanup_forever(self):
        self.cfg.live_backend_close_timeout = 0.3
        calls = self.capture_calls()
        ws, _ = await self.start_live()
        self.say_user("do something")
        self.delegate()
        await self.until(lambda: self.backend.sessions and self.backend.sessions[-1].submits)
        self.backend.sessions[-1].close_gate = asyncio.Event()  # close() never returns
        await ws.send_json({"type": "end"})
        await asyncio.wait_for(calls[0].cleaned.wait(), 5)
        await self.until(lambda: not self.server.app["live_calls"])

    async def test_a_hanging_session_start_send_is_bounded(self):
        class HangConn(FakeConn):
            async def send(self, ev):
                if ev["type"] == "session.start":
                    await asyncio.sleep(3600)
                await super().send(ev)

        class HangProvider(FakeProvider):
            async def connect(self, timeout):
                self.connects += 1
                c = HangConn(self)
                self.conns.append(c)
                return c
        call = live_mod.LiveCall(mock.Mock(closed=False), self.cfg, HangProvider(), self.backend,
                                   LiveStore(self.cfg.state_dir), live_mod.LiveStatusStore(self.cfg.state_dir), "c",
                                   lambda: True, "sid", lambda: True, 60)
        self.cfg.live_start_timeout = 0.3
        with self.assertRaises(ProviderError) as cm:
            await asyncio.wait_for(call._startup(), 3)
        self.assertEqual(cm.exception.code, "start_timeout")
        self.assertIsNotNone(call.conn)  # kept so cleanup closes it


if __name__ == "__main__":
    unittest.main()
