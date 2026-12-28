"""Native gateway lifecycle flags prevent an unreported Live draft becoming an orphan.
Verified contract: tui_gateway/methods_session.py session.create and _Resume.record.
Fixtures only: no real session or gateway mutation.
"""
import asyncio
import sys
import tempfile
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
_saved_stdout = sys.stdout
from voice_hermes import worker as W
sys.stdout = _saved_stdout

class NativeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def params(self, *, live, resumed=False):
        w = W.Worker()
        calls = []
        class Client:
            async def rpc(self, method, **kw):
                calls.append((method, kw))
                return {'session_id': 'runtime-fixture', 'stored_session_id': 'saved-fixture'}
        async def connect():
            w.client = Client()
        async def pump():
            await asyncio.Event().wait()
        w.connect, w.pump = connect, pump
        try:
            with patch.object(W, 'check_quick_home'), patch.object(W, '_send'):
                await w.handle({'cmd': 'open', 'quick': live, 'live': live,
                                'session_id': 'saved-fixture' if resumed else None})
            return calls[0]
        finally:
            if w._pump:
                w._pump.cancel()
                await asyncio.gather(w._pump, return_exceptions=True)

    async def test_new_live_is_hidden_before_reply_and_transport_owned(self):
        name, kw = await self.params(live=True)
        self.assertEqual(name, 'session.create')
        self.assertIs(kw.get('hidden'), True)
        self.assertIs(kw.get('close_on_disconnect'), True)

    async def test_resumed_live_uses_transport_owned_runtime(self):
        name, kw = await self.params(live=True, resumed=True)
        self.assertEqual(name, 'session.resume')
        self.assertIs(kw.get('close_on_disconnect'), True)
        self.assertTrue(kw.get('omit_messages'))

    async def test_normal_create_contract_stays_unchanged(self):
        name, kw = await self.params(live=False)
        self.assertEqual((name, kw), ('session.create', {'source': 'gui'}))

    async def test_normal_resume_contract_stays_unchanged(self):
        name, kw = await self.params(live=False, resumed=True)
        self.assertEqual(name, 'session.resume')
        self.assertNotIn('close_on_disconnect', kw)
        self.assertNotIn('hidden', kw)

class SnapshotLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_removes_snapshot_when_worker_crashes_or_call_is_cancelled(self):
        from voice_hermes.backend import GatewayBackend
        for error in (RuntimeError('worker crashed'), asyncio.CancelledError()):
            with tempfile.TemporaryDirectory() as d:
                backend = GatewayBackend(SimpleNamespace(state_dir=Path(d)))
                seen = []
                class Worker:
                    stopped = False
                    async def call(self, command, **params):
                        path = Path(params['scratch_dir'])
                        seen.append(path)
                        (path / 'sensitive-snapshot-fixture').write_text('fixture only')
                        raise error
                    async def stop(self):
                        self.stopped = True
                w = Worker()
                async def make_worker(profile):
                    return w
                backend._worker_for = make_worker
                with self.assertRaises(type(error)):
                    await backend.live_context('fixture question')
                self.assertTrue(w.stopped)
                self.assertTrue(seen)
                self.assertFalse(seen[0].exists())
                self.assertEqual(list((Path(d) / 'tmp').iterdir()), [])

    async def test_live_store_is_read_only_but_never_claimed_immutable(self):
        with tempfile.TemporaryDirectory() as d:
            source, dest = Path(d) / 'source.db', Path(d) / 'copy.db'
            with sqlite3.connect(source) as c:
                c.execute('create table fixture (n integer)')
                c.execute('insert into fixture values (1)')
            real_connect = sqlite3.connect
            with patch.object(W.sqlite3, 'connect', wraps=real_connect) as connect:
                W.snapshot_sqlite(str(source), str(dest))
            uri = connect.call_args_list[0].args[0]
            self.assertIn('mode=ro', uri)
            self.assertNotIn('immutable', uri)
            with real_connect(dest) as c:
                self.assertEqual(c.execute('select n from fixture').fetchone(), (1,))