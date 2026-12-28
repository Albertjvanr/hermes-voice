"""No provider calls or real accounts: use the actual task store and HTTP guard."""
import asyncio
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from aiohttp import ClientSession
from fakes import enroll_owner, make_config
from test_quick import QuickBase
from voice_hermes.progress import TaskFeed, STALE_SECONDS


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.addCleanup(shutil.rmtree, self.cfg.state_dir)
        enroll_owner(self.cfg)
        self.now = 10000
        self.feed = TaskFeed(self.cfg, 'default', clock=lambda: self.now)

    def test_durable_milestones_and_terminal_state(self):
        key = self.feed.start('progress')
        self.now += 60
        self.feed.update(key, done=2)
        again = TaskFeed(self.cfg, 'default', clock=lambda: self.now)
        task, = again.list()
        self.assertEqual((task['id'], task['done'], task['percent']), (key, 2, 40))
        self.assertEqual(task['updated'] - task['started'], 60)
        self.assertEqual((self.cfg.state_dir/'tasks.db').stat().st_mode & 0o777, 0o600)
        for n in [1, 5, 99, True, -1, 2.7]:
            with self.assertRaises(ValueError):
                again.update(key, done=n)
        again.update(key, state='completed')
        with self.assertRaises(ValueError):
            self.feed.update(key, state='running')
        self.now += STALE_SECONDS + 1
        task, = self.feed.list()
        self.assertEqual((task['percent'], task['state'], task['updated']), (100, 'completed', 10060))

    def test_stale_heartbeat_attention_and_failure(self):
        key = self.feed.start('verification')
        self.now += STALE_SECONDS + 1
        task, = self.feed.list()
        self.assertEqual(task['state'], 'stale')
        self.assertIsNone(task['percent'])
        for state in ('running', 'needs_attention', 'running', 'failed'):
            self.feed.update(key, state=state)
            self.assertEqual(self.feed.list()[0]['state'], state)
        self.assertIsNone(self.feed.list()[0]['percent'])

    def test_scope_bound_even_for_same_profile_and_copied_tasks(self):
        key = self.feed.start('transcript')
        other = make_config()
        self.addCleanup(shutil.rmtree, other.state_dir)
        enroll_owner(other, username='another')
        shutil.copyfile(self.cfg.state_dir/'tasks.db', other.state_dir/'tasks.db')
        for feed in (TaskFeed(other, 'default'), TaskFeed(self.cfg, 'beta')):
            self.assertEqual(feed.list(), [])
            with self.assertRaises(ValueError):
                feed.update(key, state='failed')

    def test_reject_invalid_publication_and_unenrolled_owner(self):
        for value in ('../state', 'read /private', '<svg>', 'line\n', '', None, []):
            with self.assertRaises(ValueError):
                TaskFeed(self.cfg, value)
            with self.assertRaises(ValueError):
                self.feed.start(value)
            with self.assertRaises(ValueError):
                self.feed.update(value)
        key = self.feed.start('progress')
        with self.assertRaises(ValueError):
            self.feed.update(key, state='unknown')
        other = make_config()
        self.addCleanup(shutil.rmtree, other.state_dir)
        from voice_hermes.accounts import AccountDB
        AccountDB(other.state_dir)
        with self.assertRaises(ValueError):
            TaskFeed(other, 'default').start('progress')

    def test_invalid_rows_are_not_public_and_symlinks_refused(self):
        key = self.feed.start('progress')
        path = self.cfg.state_dir / 'tasks.db'
        db = sqlite3.connect(path)
        try:
            with db:
                db.execute('UPDATE tasks SET kind=? WHERE id=?', ('unreviewed text', key))
        finally:
            db.close()
        self.assertEqual(self.feed.list(), [])
        with self.assertRaises(ValueError):
            self.feed.update(key)
        target = path.rename(path.with_suffix('.old'))
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            self.feed.list()
        with self.assertRaises(OSError):
            self.feed.start('progress')

    def test_bounded_recent_history_keeps_open_and_other_profile(self):
        active = self.feed.start('progress')
        other = TaskFeed(self.cfg, 'beta')
        separate = other.start('verification')
        other.update(separate, state='failed')
        for _ in range(15):
            self.feed.update(self.feed.start('transcript'), state='completed')
        rows = self.feed.list()
        self.assertEqual(len(rows), 13)
        self.assertEqual(rows[0]['id'], active)
        self.assertEqual(other.list()[0]['id'], separate)

    def test_automatic_producer_reports_exit_without_exception_text(self):
        with self.assertRaises(RuntimeError):
            with self.feed.track('verification') as key:
                self.feed.update(key, done=1)
                raise RuntimeError('sensitive failure detail')
        task, = self.feed.list()
        self.assertEqual((task['state'], task['done']), ('failed', 1))
        self.assertNotIn('sensitive', str(task))
        with self.feed.track('verification') as key:
            self.assertEqual(self.feed.list()[0]['id'], key)
        self.assertEqual(self.feed.list()[0]['state'], 'completed')


class ReadbackTests(QuickBase):
    async def asyncSetUp(self):
        self.addCleanup(lambda: shutil.rmtree(self.cfg.state_dir, ignore_errors=True))
        await super().asyncSetUp()
        self.url = self.base + '/api/profiles/default/tasks'
        self.feed = TaskFeed(self.cfg, 'default')

    async def test_denials_and_profile_isolation(self):
        self.feed.start('progress')
        async with ClientSession() as anon:
            self.assertEqual((await anon.get(self.url)).status, 401)
        self.assertEqual((await self.http.post(self.url)).status, 405)
        self.assertEqual((await self.http.get(self.url, headers={'Origin':'https://other.invalid'})).status, 403)
        self.assertEqual((await self.http.get(self.url.replace('default', 'missing'))).status, 404)
        self.assertEqual((await self.http.get(self.url+'?path=private')).status, 400)
        beta = await self.http.get(self.url.replace('default', 'beta'))
        self.assertEqual((await beta.json())['tasks'], [])
        self.assertEqual((await self.http.get(self.base + '/state/tasks.db')).status, 404)
        r = await self.http.post(self.base+'/api/logout', headers={'Origin':self.base, 'X-CSRF-Token':self.csrf})
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.http.get(self.url)).status, 401)

    async def test_end_clear_second_call_and_fresh_sign_in(self):
        key = self.feed.start('progress')
        ws = await self.quick()
        await self.ready(ws)
        await ws.send_json({'type':'end'})
        await self.until(lambda:self.backend.sessions[-1].closed)
        self.assertEqual((await self.clear()).status, 200)
        self.feed.update(key, done=1)
        ws = await self.connect(self.csrf, 'default')
        await self.ready(ws)
        await ws.send_json({'type':'end'})
        await self.until(lambda:self.backend.sessions[-1].closed)
        await self.login()
        r = await self.http.get(self.url)
        self.assertEqual(r.headers['Cache-Control'], 'no-store')
        task, = (await r.json())['tasks']
        self.assertEqual((task['id'], task['done']), (key, 1))
        self.assertEqual(set(task), {'id','title','state','steps','done','started','updated','percent'})

    async def test_revoked_during_read_and_store_failure(self):
        with patch.object(TaskFeed, 'list', side_effect=sqlite3.DatabaseError('private details')):
            r = await self.http.get(self.url)
            self.assertEqual(r.status, 503)
            self.assertNotIn('private', await r.text())
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.backend.list_profiles
        async def slow():
            entered.set()
            await release.wait()
            return await original()
        self.backend.list_profiles = slow
        pending = asyncio.create_task(self.http.get(self.url))
        await asyncio.wait_for(entered.wait(), 2)
        await self.http.post(self.base+'/api/logout', headers={'Origin':self.base, 'X-CSRF-Token':self.csrf})
        release.set()
        self.assertEqual((await pending).status, 401)
