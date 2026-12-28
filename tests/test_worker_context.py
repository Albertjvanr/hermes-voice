"""Worker side of the Live finish work: the read-only Hermes context reader, the voice-live submit surface and the
created-session announcement. Libraries, gateway and provider are FIXTURES; nothing here touches the real home."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_stdout = sys.stdout
from voice_hermes import worker as W  # noqa: E402

sys.stdout = _stdout
from voice_hermes.backend import WorkerProcess  # noqa: E402

REPO = Path(os.environ.get('VOICE_TEST_REPO', '/nonexistent/voice-tests/hermes-agent'))
SECRET_SENTINEL = 'sk-' + 'X' * 40  # synthetic redaction fixture, never a provider credential


class FakeClient:
    def __init__(self):
        self.events: asyncio.Queue = asyncio.Queue()
        self.calls: list = []

    async def rpc(self, method, **kw):
        self.calls.append((method, kw))
        if method == "prompt.submit":
            return {"admission_id": "adm1", "status": "queued", "execution_generation": 1}
        if method in ("session.create", "session.resume"):
            return {"session_id": "rt1", "stored_session_id": "st1"}
        return {}


class SubmitSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent: list = []
        orig = W._send
        W._send = lambda obj: self.sent.append(obj.get("event", obj))
        self.addCleanup(lambda: setattr(W, "_send", orig))
        self.w = W.Worker()
        self.client = FakeClient()

        async def connect():
            self.w.client = self.client
        self.w.connect = connect

        async def no_pump():
            await asyncio.sleep(3600)
        self.w.pump = no_pump
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        if self.w._pump:
            self.w._pump.cancel()
        for t in list(self.w._tasks):
            await asyncio.gather(t, return_exceptions=True)

    async def submit_params(self, **req):
        await self.w.handle({"cmd": "submit", "text": "do it", **req})
        for _ in range(30):
            await asyncio.sleep(0)
        return next(kw for m, kw in self.client.calls if m == "prompt.submit")

    async def test_live_submit_uses_the_voice_live_surface_and_no_voice_turn(self):
        W.check_quick_home = lambda: None
        await self.w.handle({"cmd": "open", "session_id": None, "quick": True, "live": True})
        kw = await self.submit_params(voice_context="User: hi\nLive assistant: hello")
        self.assertEqual(kw["surface"], "voice-live")
        self.assertEqual(kw["voice_context"], "User: hi\nLive assistant: hello")
        self.assertNotIn("voice_turn", kw)

    async def test_live_voice_context_is_bounded_to_the_gateway_limit(self):
        W.check_quick_home = lambda: None
        await self.w.handle({"cmd": "open", "session_id": None, "quick": True, "live": True})
        kw = await self.submit_params(voice_context="x" * 20000)
        self.assertLessEqual(len(kw["voice_context"]), 6000)

    async def test_normal_and_quick_submit_are_unchanged(self):
        await self.w.handle({"cmd": "open", "session_id": None})
        kw = await self.submit_params(voice_context="should be ignored outside live")
        self.assertIs(kw["voice_turn"], True)
        self.assertNotIn("surface", kw)
        self.assertNotIn("voice_context", kw)
        self.assertEqual(kw['text'], 'do it')
        self.assertIn('Do not address the user by name', kw.get('api_text', ''))
        self.assertIn('Skip routine acknowledgements', kw['api_text'])
        self.assertTrue(kw['api_text'].endswith('\ndo it'))

    def test_quick_conversation_style(self):
        from voice_hermes.talk_worker import RULES
        self.assertIn('Do not address the user by name', RULES)
        self.assertNotIn('Example Caller', RULES)
        self.assertIn('Skip routine acknowledgements', RULES)

    async def test_transcript_style_is_model_only_for_both_paths(self):
        from voice_hermes.talk_worker import RULES
        await self.w.handle({'cmd': 'open', 'session_id': None})
        kw = await self.submit_params(text='Compare the options.')
        self.assertEqual(kw['text'], 'Compare the options.')
        self.assertTrue(kw['api_text'].endswith('\n' + kw['text']))
        for mode, prompt in [('quick', RULES), ('normal', kw['api_text'])]:
            with self.subTest(mode=mode):
                self.assertNotIn('Avoid markup', prompt)
                for cue in ('conversational', 'Markdown', '**', 'blank line', 'bullet', 'label'):
                    self.assertIn(cue, prompt)

    async def test_open_announces_the_created_session_before_it_returns(self):
        await self.w.handle({"cmd": "open", "session_id": None})
        opened = [e for e in self.sent if e.get("type") == "opened"]
        self.assertEqual(opened, [{"type": "opened", "session_id": "st1"}])

    async def test_resumed_session_is_not_announced_as_created(self):
        await self.w.handle({"cmd": "open", "session_id": "st1"})
        self.assertEqual([e for e in self.sent if e.get("type") == "opened"], [])


class FakeProc:
    def __init__(self, lines):
        self.stdout = asyncio.StreamReader()
        for line in lines:
            self.stdout.feed_data((json.dumps(line) + "\n").encode())
        self.stdout.feed_eof()


class WorkerProcessCreatedTests(unittest.IsolatedAsyncioTestCase):
    async def test_opened_event_is_recorded_and_reported_but_not_queued_as_a_backend_event(self):
        got = []
        wp = WorkerProcess(type("C", (), {})(), None)
        wp.on_opened = got.append
        wp.proc = FakeProc([{"event": {"type": "ready"}}, {"event": {"type": "opened", "session_id": "gw-1"}},
                            {"event": {"type": "delta", "text": "hi"}}])
        await wp._read()
        self.assertEqual(wp.opened_id, "gw-1")
        self.assertEqual(got, ["gw-1"])
        self.assertEqual(wp.events.get_nowait(), {"type": "delta", "text": "hi"})

    async def test_callback_errors_cannot_break_the_reader(self):
        wp = WorkerProcess(type("C", (), {})(), None)

        def boom(_):
            raise RuntimeError("x")
        wp.on_opened = boom
        wp.proc = FakeProc([{"event": {"type": "opened", "session_id": "gw-2"}}, {"event": {"type": "delta", "text": "ok"}}])
        await wp._read()
        self.assertEqual(wp.opened_id, "gw-2")
        self.assertEqual(wp.events.get_nowait()["text"], "ok")


# ---- the read-only context reader ---------------------------------------------------------------------------------
class HolographicMemoryProvider:
    """Stands in for the plugin class (same class and `name`); records how the reader used it."""
    instances: list = []
    block = "PROVIDER_BLOCK_SENTINEL"
    recall = "RECALL_SENTINEL"
    fail = None  # callable or None: raised from system_prompt_block

    def __init__(self, config=None):
        self.config = config
        self.inits, self.queries, self.shut = [], [], False
        self.snapshot_seen = None
        self.alias_seen = None
        type(self).instances.append(self)

    name = "holographic"

    def is_available(self):
        return True

    def initialize(self, session_id, **kw):
        self.inits.append((session_id, kw))
        self.snapshot_seen = Path(self.config["db_path"]).exists()
        self.alias_seen = sys.modules.get("hermes_state_wal")

    def system_prompt_block(self):
        if type(self).fail:
            raise type(self).fail
        return type(self).block

    def prefetch(self, query, **kw):
        self.queries.append(query)
        return type(self).recall

    def shutdown(self):
        self.shut = True


class OtherProvider(HolographicMemoryProvider):
    name = "someone-else"


def make_provider(cls=HolographicMemoryProvider, **attrs):
    sub = type(cls.__name__ if cls is OtherProvider else "HolographicMemoryProvider", (cls,),
               {"instances": [], "block": cls.block, "recall": cls.recall, "fail": None, **attrs})
    return sub


def loaders(**over):
    base = {"soul": lambda home: "SOUL_SENTINEL", "builtin": lambda cfg: ("MEMFILE_SENTINEL", "USERFILE_SENTINEL"),
            "provider": lambda name: None, "config": lambda: {"memory": {"provider": "holographic"}},
            "redact": lambda t: t.replace(SECRET_SENTINEL, "[redacted]"), "home": lambda: Path("/nonexistent-home"),
            "wal_alias": lambda: __import__("contextlib").nullcontext()}
    base.update(over)
    return base


def make_db(path: Path, wal=True):
    import sqlite3
    c = sqlite3.connect(str(path))
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.executescript("CREATE TABLE facts(fact_id INTEGER PRIMARY KEY, content TEXT, recall_count INTEGER DEFAULT 0);"
                    "INSERT INTO facts(content) VALUES ('alpha'),('beta');")
    c.commit()
    return c


class SnapshotSeam(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.scratch = Path(self.tmp.name) / "scratch"
        self.scratch.mkdir()
        self.db = self.home / "memory_store.db"
        self.keep_open = make_db(self.db)  # a live writer holding the WAL, like the gateway
        self.addCleanup(self.keep_open.close)
        W.SNAPSHOT_PARENT = str(self.scratch)
        self.addCleanup(lambda: setattr(W, "SNAPSHOT_PARENT", None))
        self.cfg = {"memory": {"provider": "holographic"},
                    "plugins": {"hermes-memory-store": {"db_path": "$HERMES_HOME/memory_store.db", "auto_extract": "true", "hrr_dim": 8192}}}

    def fingerprint(self):
        import sqlite3
        c = sqlite3.connect("file:%s?mode=ro" % self.db, uri=True)
        try:
            return (c.execute("select sql from sqlite_master order by name").fetchall(),
                    c.execute("select fact_id, content, recall_count from facts").fetchall())
        finally:
            c.close()

    def files(self):
        return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.home.iterdir()}

    def read(self, cls, query="q", **ld):
        return W.read_live_context(query, check=lambda: None, loaders=loaders(
            provider=lambda name: cls(), config=lambda: self.cfg, home=lambda: self.home, **ld))

    def test_provider_reads_a_private_snapshot_never_the_original_and_original_is_untouched(self):
        cls = make_provider()
        before_fp, before_files = self.fingerprint(), self.files()
        out = self.read(cls)
        self.assertEqual(out["sections"]["provider"], "PROVIDER_BLOCK_SENTINEL")
        self.assertEqual(out["sections"]["recall"], "RECALL_SENTINEL")
        self.assertEqual(out["unavailable"], [])
        orig, inst = cls.instances[0], cls.instances[1]  # the loader's instance is never initialised
        self.assertEqual(orig.inits, [])
        self.assertEqual(inst.inits[0][1]["agent_context"], "subagent")
        self.assertEqual(inst.queries, ["q"])
        self.assertTrue(inst.shut)
        self.assertTrue(inst.snapshot_seen)
        path = Path(inst.config["db_path"])
        self.assertNotEqual(path, self.db)
        self.assertTrue(str(path).startswith(str(self.scratch)))
        self.assertEqual(inst.config["auto_extract"], "true")  # configured options carried over
        self.assertEqual(inst.config["hrr_dim"], 8192)
        self.assertFalse(path.parent.exists())  # deleted
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(self.fingerprint(), before_fp)  # schema, facts, recall counts
        self.assertEqual(self.files(), before_files)  # no new -wal/-shm, no rewrite, no mtime change

    def test_snapshot_dir_and_file_are_private_while_it_exists(self):
        modes = []

        class Spy(HolographicMemoryProvider):
            def initialize(self, session_id, **kw):
                p = Path(self.config["db_path"])
                modes.append((p.parent.stat().st_mode & 0o777, p.stat().st_mode & 0o777))
                super().initialize(session_id, **kw)
        self.read(make_provider(Spy))
        self.assertEqual(modes, [(0o700, 0o600)])

    def test_scratch_is_deleted_when_the_provider_raises_or_is_cancelled(self):
        for exc in (RuntimeError("boom"), KeyboardInterrupt(), asyncio.CancelledError()):
            cls = make_provider(fail=exc)
            try:
                out = self.read(cls)
                self.assertIn("provider", out["unavailable"])
            except BaseException as e:
                self.assertIsInstance(e, (KeyboardInterrupt, asyncio.CancelledError))
            self.assertEqual(list(self.scratch.iterdir()), [], repr(exc))
            self.assertTrue(cls.instances[-1].shut or cls.instances[-1].inits == [], repr(exc))

    def test_scratch_is_deleted_when_the_copy_itself_fails_and_nothing_is_created_for_a_missing_store(self):
        def bad_copy(src, dst, **kw):
            raise OSError("disk")
        orig = W.snapshot_sqlite
        W.snapshot_sqlite = bad_copy
        try:
            self.assertIn("provider", self.read(make_provider())["unavailable"])
        finally:
            W.snapshot_sqlite = orig
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.db.rename(self.home / "moved.db")
        out = self.read(make_provider())
        self.assertIn("provider", out["unavailable"])
        self.assertFalse(self.db.exists())  # mode=ro never creates the original
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_oversized_store_is_refused_without_a_copy(self):
        W.SNAPSHOT_MAX_BYTES, old = 10, W.SNAPSHOT_MAX_BYTES
        try:
            self.assertIn("provider", self.read(make_provider())["unavailable"])
        finally:
            W.SNAPSHOT_MAX_BYTES = old
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_unknown_provider_and_non_profile_scope_are_reported_unavailable_not_read(self):
        other = make_provider(OtherProvider)
        out = self.read(other)
        self.assertIn("provider", out["unavailable"])
        self.assertEqual(other.instances[0].inits, [])
        self.assertEqual(len(other.instances), 1)
        self.cfg["plugins"]["hermes-memory-store"]["scope"] = "user"
        cls = make_provider()
        self.assertIn("provider", self.read(cls)["unavailable"])
        self.assertEqual(len(cls.instances), 1)

    def test_unavailable_store_status_is_reported_without_its_text(self):
        cls = make_provider(block="# Holographic Memory\nUnavailable this session: cannot open /x (ModuleNotFoundError: y).")
        out = self.read(cls)
        self.assertIn("provider", out["unavailable"])
        self.assertNotIn("ModuleNotFoundError", json.dumps(out))
        self.assertTrue(cls.instances[1].shut)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_no_query_means_no_recall(self):
        cls = make_provider()
        out = self.read(cls, query=None)
        self.assertNotIn("recall", out["sections"])
        self.assertEqual(cls.instances[1].queries, [])

    def test_canonical_wal_helper_is_aliased_only_while_the_snapshot_is_initialised_and_restored(self):
        marker = object()
        calls = []
        helper = lambda conn, **kw: calls.append(kw)  # noqa: E731
        self.assertNotIn("hermes_state_wal", sys.modules)
        cls = make_provider()
        W.read_live_context("q", check=lambda: None, loaders=loaders(
            provider=lambda name: cls(), config=lambda: self.cfg, home=lambda: self.home,
            wal_alias=lambda: W.scoped_wal_alias(helper)))
        seen = cls.instances[1].alias_seen
        self.assertIs(seen.apply_wal_with_fallback, helper)  # the SAME canonical callable, not a copy
        self.assertNotIn("hermes_state_wal", sys.modules)  # restored
        sys.modules["hermes_state_wal"] = prev = types_module("hermes_state_wal")  # a real one is left alone
        try:
            with W.scoped_wal_alias(helper):
                self.assertIs(sys.modules["hermes_state_wal"], prev)
        finally:
            del sys.modules["hermes_state_wal"]

    def test_alias_is_restored_when_initialisation_fails(self):
        helper = lambda conn, **kw: None  # noqa: E731
        with self.assertRaises(RuntimeError):
            with W.scoped_wal_alias(helper):
                raise RuntimeError("x")
        self.assertNotIn("hermes_state_wal", sys.modules)
        sys.modules["hermes_state_wal"] = old = types_module("hermes_state_wal", fn=None)  # present but unusable: replaced, then restored
        try:
            with W.scoped_wal_alias(helper):
                self.assertIsNot(sys.modules["hermes_state_wal"], old)
            self.assertIs(sys.modules["hermes_state_wal"], old)
        finally:
            del sys.modules["hermes_state_wal"]


def types_module(name, fn=True):
    import types
    m = types.ModuleType(name)
    if fn:
        m.apply_wal_with_fallback = lambda *a, **k: "wal"
    return m


class ReadLiveContextTests(unittest.TestCase):
    def test_runs_the_default_home_check_first_and_refuses_when_it_fails(self):
        def deny():
            raise ValueError("quick call is only available on the default profile home")
        with self.assertRaises(ValueError):
            W.read_live_context(None, check=deny, loaders=loaders())

    def test_collects_persona_and_builtin_memory(self):
        out = W.read_live_context(None, check=lambda: None, loaders=loaders())
        s = out["sections"]
        self.assertEqual((s["persona"], s["memory"], s["user"]), ("SOUL_SENTINEL", "MEMFILE_SENTINEL", "USERFILE_SENTINEL"))

    def test_disabled_memory_flags_are_honoured_by_the_builtin_loader_result(self):
        out = W.read_live_context(None, check=lambda: None, loaders=loaders(builtin=lambda cfg: (None, "USERFILE_SENTINEL")))
        self.assertNotIn("memory", out["sections"])
        self.assertEqual(out["sections"]["user"], "USERFILE_SENTINEL")

    def test_one_source_failing_does_not_lose_the_others_and_raw_errors_are_not_returned(self):
        def bad(home):
            raise RuntimeError("RAW_ERROR_TEXT with secret")
        out = W.read_live_context(None, check=lambda: None, loaders=loaders(soul=bad))
        self.assertIn("persona", out["unavailable"])
        self.assertEqual(out["sections"]["memory"], "MEMFILE_SENTINEL")
        self.assertNotIn("RAW_ERROR_TEXT", json.dumps(out))

    def test_redaction_is_applied_and_a_failing_redactor_fails_closed(self):
        out = W.read_live_context(None, check=lambda: None,
                                  loaders=loaders(builtin=lambda cfg: ("key " + SECRET_SENTINEL, None)))
        self.assertNotIn(SECRET_SENTINEL, json.dumps(out))

        def broken(_):
            raise RuntimeError("no redactor")
        out = W.read_live_context(None, check=lambda: None, loaders=loaders(redact=broken))
        self.assertEqual(out["sections"], {})
        self.assertTrue({"persona", "memory", "user"} <= set(out["unavailable"]))

    def test_sections_are_size_capped_in_the_worker(self):
        out = W.read_live_context(None, check=lambda: None, loaders=loaders(soul=lambda home: "s" * 500000))
        self.assertLessEqual(len(out["sections"]["persona"]), W.LIVE_CONTEXT_SECTION_MAX)


@unittest.skipUnless(REPO.is_dir(), "hermes repo not installed")
class RealLibraryReaderTests(unittest.TestCase):
    """Uses the INSTALLED canonical loaders against a throw-away HERMES_HOME (never the real one)."""

    def run_reader(self, home: Path, query=None):
        code = ("import json,sys\n"
                "sys.path.insert(0, %r)\n" % str(Path(__file__).resolve().parent.parent) +
                "from voice_hermes import worker as W\n"
                "out = W.read_live_context(%r, check=lambda: None)\n" % query +
                "sys.__stdout__.write(json.dumps(out))\n")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "HERMES_HOME": str(home),
               "PYTHONPATH": str(REPO), "VOICE_HERMES_REPO": str(REPO)}
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120, cwd=str(home))
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout.splitlines()[-1])

    def test_reads_soul_and_builtin_memory_with_the_canonical_loaders_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "SOUL.md").write_text("I am SOUL_REAL_SENTINEL, calm and precise.\n")
            (home / "memories").mkdir()
            (home / "memories" / "MEMORY.md").write_text("MEMFILE_REAL_SENTINEL prefers tea\n")
            (home / "memories" / "USER.md").write_text("USERFILE_REAL_SENTINEL lives in Utrecht\n")
            (home / "config.yaml").write_text("memory:\n  memory_enabled: true\n  user_profile_enabled: true\n  provider: ''\n")
            before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
            out = self.run_reader(home)
            after = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
            for p, data in before.items():
                self.assertEqual(after.get(p), data, "existing file changed: %s" % p.name)
            self.assertEqual(out["unavailable"], [])
            self.assertIn("SOUL_REAL_SENTINEL", out["sections"]["persona"])
            self.assertIn("MEMFILE_REAL_SENTINEL", out["sections"]["memory"])
            self.assertIn("USERFILE_REAL_SENTINEL", out["sections"]["user"])

    def test_disabled_flags_keep_memory_out(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "memories").mkdir()
            (home / "memories" / "MEMORY.md").write_text("MEMFILE_REAL_SENTINEL\n")
            (home / "memories" / "USER.md").write_text("USERFILE_REAL_SENTINEL\n")
            (home / "config.yaml").write_text("memory:\n  memory_enabled: false\n  user_profile_enabled: false\n  provider: ''\n")
            out = self.run_reader(home)
            self.assertNotIn("MEMFILE_REAL_SENTINEL", json.dumps(out))
            self.assertNotIn("USERFILE_REAL_SENTINEL", json.dumps(out))


PLUGIN_DIR = Path(os.environ.get('VOICE_TEST_PLUGIN','/nonexistent/voice-tests/plugin'))


@unittest.skipUnless(REPO.is_dir() and PLUGIN_DIR.is_dir(), "hermes repo / holographic plugin not installed")
class RealHolographicPluginTests(unittest.TestCase):
    """The REAL installed plugin (canonical loader, canonical sqlite_support WAL helper through the scoped alias) on a
    throw-away source database: the source must be byte-identical afterwards and the scratch copy gone."""

    def test_real_plugin_reads_a_snapshot_of_a_wal_store_and_leaves_the_source_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home, scratch = root / "home", root / "scratch"
            home.mkdir()
            scratch.mkdir()
            (home / "plugins").mkdir()
            (home / "plugins" / "holographic").symlink_to(PLUGIN_DIR)  # the installed plugin, discovered by the canonical loader
            code = f"""
import json, sys, hashlib, os, glob
sys.path[:0] = [{str(REPO)!r}, {str(Path(__file__).resolve().parent.parent)!r}]
sys.stdout = sys.__stderr__
from voice_hermes import worker as W
W.SNAPSHOT_PARENT = {str(scratch)!r}
src = {str(home / "memory_store.db")!r}
cfg = {{"memory": {{"provider": "holographic"}}, "plugins": {{"hermes-memory-store": {{"db_path": src, "hrr_dim": 64, "auto_extract": "true"}}}}}}
# Build and checkpoint the source with the real store. A subsequent mode=ro reader may
# create empty SQLite lock sidecars; the data/schema/facts must remain byte-identical.
import plugins.memory as pm
prov = pm.load_memory_provider("holographic", register_skills=False)
assert prov is not None
with W.scoped_wal_alias():
    w = type(prov)(config=cfg["plugins"]["hermes-memory-store"])
    w.initialize("seed", hermes_home={str(home)!r}, agent_context="primary")
    from importlib import import_module
    w._store.add_fact("Masha prefers green tea in the morning", category="general")
    w.shutdown()
def snap():
    out = {{}}
    for p in [src]:
        out[os.path.basename(p)] = (os.path.getsize(p), hashlib.sha256(open(p, "rb").read()).hexdigest())
    return out
before = snap()
res = W.read_live_context("Masha tea", check=lambda: None, loaders={{"config": lambda: cfg, "home": lambda: __import__("pathlib").Path({str(home)!r}),
        "soul": lambda h: None, "builtin": lambda c: (None, None)}})
after = snap()
sys.__stdout__.write(json.dumps({{"res": res, "same": before == after, "alias": "hermes_state_wal" in sys.modules,
                                   "scratch": os.listdir({str(scratch)!r})}}))
"""
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "HERMES_HOME": str(home), "PYTHONPATH": str(REPO)}
            r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                               timeout=180, cwd=str(root))
            self.assertEqual(r.returncode, 0, r.stderr[-1500:])
            out = json.loads(r.stdout.splitlines()[-1])
            self.assertTrue(out["same"], "source database content changed")
            self.assertFalse(out["alias"])
            self.assertEqual(out["scratch"], [])
            self.assertEqual(out["res"]["unavailable"], [])
            self.assertIn("provider", out["res"]["sections"])
            self.assertIn("green tea", out["res"]["sections"].get("recall", ""))


if __name__ == "__main__":
    unittest.main()
