"""Offline lifecycle fixtures: no gateway, provider, subprocess or external lookup."""
import asyncio
import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from voice_hermes import quick_reads, talk_worker
from voice_hermes.config import Config
from voice_hermes.talk import Talk

_stdout = sys.stdout
from voice_hermes import worker  # importing the subprocess entry point redirects stdout
sys.stdout = _stdout


def frame(kind, name='web_search', tool_id='a', **fields):
    payload = dict(tool_id=tool_id, name=name, args={'command': 'private'}, context='/private',
                   result='private', labels=['private'], **fields)
    return dict(type=kind, session_id='ours', admission_id='mine', execution_generation=7, payload=payload)


class FullActivity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.w = worker.Worker()
        self.w.sid = 'ours'
        self.events = []
        self.enterContext(patch.object(worker, '_send', lambda msg: self.events.append(msg['event'])))
        self.w._bind(dict(status='started', admission_id='mine', execution_generation=7))
        self.w.on_event(frame('message.start'))
        self.events.clear()

    def check_codes(self, *codes):
        self.assertEqual(self.events, [dict(type='activity', code=c, turn_id='mine') for c in codes])

    def test_native_lifecycle_is_code_only(self):
        for name, code in [('web_search', 'search'), ('read_file', 'read'), ('patch', 'edit'),
                           ('terminal', 'command'), ('ha_call_service', 'device'), ('verify', 'verify'),
                           ('unknown/private', 'working')]:
            with self.subTest(name=name):
                self.events.clear()
                self.w.on_event(frame('tool.start', name))
                self.w.on_event(frame('tool.complete', name, is_error=False))
                self.check_codes(code, 'thinking')

    def test_overlapping_calls_wait_for_last_completion(self):
        self.w.on_event(frame('tool.start'))
        self.w.on_event(frame('tool.start', tool_id='b'))
        self.w.on_event(frame('tool.complete', tool_id='other'))
        self.w.on_event(frame('tool.complete', is_error=False))
        self.w.on_event(frame('tool.complete', tool_id='b', is_error=True))
        self.check_codes('search', 'search', 'lookup_failed')

    def test_foreign_stale_live_and_non_lifecycle_frames_are_silent(self):
        for kind in ('tool.generating', 'tool.progress', 'tool.started', 'tool.completed', 'thinking.delta'):
            self.w.on_event(frame(kind))
        for changes in [dict(admission_id=None), dict(admission_id='other'), dict(session_id='other'),
                        dict(execution_generation=6)]:
            self.w.on_event({**frame('tool.start', admission_id='mine'), **changes})
        self.w.live = True
        self.w.on_event(frame('tool.start'))
        self.w.on_event(frame('tool.complete'))
        self.check_codes()
        self.assertEqual(self.w.admission_gen, 7)

    async def test_racing_frames_bind_once_and_keep_approval_routing(self):
        self.w._release()
        self.w.awaiting_start = True
        self.w.client = SimpleNamespace(events=asyncio.Queue(), rpc=AsyncMock())
        pump = asyncio.create_task(self.w.pump())
        try:
            for params in [dict(frame('tool.start'), admission_id='other'), frame('message.start'),
                           frame('tool.start', 'terminal'), frame('approval.request', prompt_id='p')]:
                self.w.client.events.put_nowait(dict(method='event', params=params))
            await asyncio.sleep(0)
            self.assertEqual(self.events, [])
            self.w._bind(dict(status='queued', admission_id='mine'))
            self.assertEqual([e['type'] for e in self.events], ['start', 'activity', 'approval'])
            await self.w.handle(dict(cmd='approve', request_id='p', choice='deny'))
            self.w.client.rpc.assert_awaited_once_with('approval.respond', session_id='ours',
                                                       execution_generation=7, prompt_id='p', choice='deny')
            self.w.on_event(frame('message.complete'))
            self.events.clear()
            self.w.on_event(frame('tool.complete'))
            self.check_codes()
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)


class QuickActivity(unittest.TestCase):
    def setUp(self):
        self.codes = []
        self.enterContext(patch.object(quick_reads, '_get', side_effect=AssertionError('network disabled')))
        self.search = self.enterContext(patch.object(quick_reads, 'search', return_value=['private']))

    def reply(self, text, name='public_search', confirmed=True, **args):
        def generate(*_, proposing=False, **kwargs):
            if proposing:
                return SimpleNamespace(name=name, arguments=json.dumps(args))
            yield 'Answer.'
        with patch.object(talk_worker, 'generate', generate):
            return ''.join(talk_worker.respond(None, [text], 'high', '', confirmed, activity=self.codes.append))

    def test_confirmed_lookups_only(self):
        for state in (False, None, 1, 'true'):
            self.reply('Search NASA', confirmed=state, query='NASA')
        self.reply('Search NASA', query='NASA privateword')
        self.search.assert_not_called()
        self.assertEqual(self.codes, [])
        self.assertEqual(self.reply('Search NASA', query='NASA'), 'Answer.')
        self.assertEqual(self.reply('2+2', 'calculate', expression='2+2'), 'Answer.')
        self.assertEqual(self.codes, ['search', 'thinking', 'calculate', 'thinking'])

    def test_failure_is_not_a_success_or_raw_exception(self):
        with patch.object(quick_reads, '_get', side_effect=TimeoutError('private')):
            text = self.reply('USD to GBP', 'exchange', base='USD', target='GBP', amount='1')
        self.assertIn("couldn't", text)
        self.assertNotIn('private', text)
        self.assertEqual(self.codes, ['exchange', 'lookup_failed'])

    def test_invalid_location_is_not_a_weather_lookup(self):
        self.reply('Forecast for London', 'forecast', city='London', country='bad')
        self.assertEqual(self.codes, [])

    @patch.object(talk_worker, 'MODEL', 'fixture-model')
    def test_text_worker_writes_separate_activity_frames(self):
        # Exercise the actual JSON-lines boundary with an offline provider and profile.
        home = Path.cwd()
        client = MagicMock()
        modules = {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: home),
            'hermes_cli.profiles': SimpleNamespace(get_profile_dir=lambda _: home),
            'agent.auxiliary_client': SimpleNamespace(resolve_provider_client=lambda *a, **kw: (client, talk_worker.MODEL)),
            'agent.codex_headers': SimpleNamespace(is_official_codex_base_url=lambda _: True),
        }
        def generate(*_, proposing=False, **kwargs):
            if proposing:
                return SimpleNamespace(name='calculate', arguments='{"expression":"2+2"}')
            yield 'Four.'
        req = {'turns': ['2+2'], 'effort': 'high'}
        stdin = io.StringIO(json.dumps(req) + '\n' + json.dumps(dict(req, confirmed=True)) + '\n')
        stdout = io.StringIO()
        with patch.dict(sys.modules, modules), patch.object(talk_worker, 'generate', generate), \
                patch.multiple(sys, stdin=stdin, stdout=stdout, path=sys.path.copy(), argv=['worker', 'text']), \
                patch.dict(os.environ, TALK_PY=sys.executable, TALK_CONTEXT='0', VOICE_HERMES_REPO=str(home)):
            talk_worker.main()
        self.assertEqual([json.loads(line) for line in stdout.getvalue().splitlines()], [
            dict(ready='text', model=talk_worker.MODEL, background=False), {'done': True},
            {'activity': 'calculate'}, {'activity': 'thinking'}, {'delta': 'Four.'}, {'done': True}])

    def test_weather_fast_path_wraps_actual_dispatch_only(self):
        question = 'Weather in London today?'
        daily = {key: [12] for key in ('temperature_2m_min', 'temperature_2m_max',
                 'precipitation_probability_max', 'wind_speed_10m_max', 'wind_gusts_10m_max', 'uv_index_max')}
        observed = []
        def forecast(*args):
            observed.append(self.codes.copy())
            return dict(location=['London', 'England', 'GB'], daily=daily)
        with patch.object(quick_reads, 'forecast', forecast):
            self.reply(question, confirmed=False)
            self.assertEqual(observed, [])
            self.assertIn('London', self.reply(question))
        self.assertEqual(observed, [['weather']])
        self.assertEqual(self.codes, ['weather', 'thinking'])

    def test_model_forecast_and_fast_path_failure(self):
        with patch.object(quick_reads, 'forecast', side_effect=TimeoutError('private')):
            self.reply('Weather in London today?', 'forecast', city='London', country='GB')
        self.assertEqual(self.codes, ['weather', 'lookup_failed'])


class QuickProtocol(unittest.IsolatedAsyncioTestCase):
    def session(self):
        with patch('voice_hermes.talk.tempfile.TemporaryDirectory'):
            session = Talk(Config(talk_only=True, talk_prepare=True), 'local', [])
        self.addAsyncCleanup(session.close)
        session.extra = AsyncMock(proc=True)
        session.text = AsyncMock(proc=True)
        return session

    async def test_confirmed_pipe_only_and_history_is_text_only(self):
        session = self.session()
        session.extra.read.side_effect = [{'activity': 'search'}]
        session.prepare('What are the planets?')
        await session.draft.task
        self.assertTrue(session.draft.failed)
        self.assertTrue(session.events.empty())
        session.text.read.side_effect = [{'activity': 'search'}, {'activity': 'thinking'},
                                         {'delta': 'Answer.'}, {'done': True}]
        await session.submit('Search NASA')
        await session.task
        self.assertEqual(session.turns, ['Search NASA', 'Answer.'])
        self.assertEqual([await session.next_event() for _ in range(session.events.qsize())], [
            dict(type='activity', code='search'), dict(type='activity', code='thinking'),
            dict(type='delta', text='Answer.'), dict(type='complete', text='Answer.')])

    async def test_bad_or_out_of_order_activity_fails_closed(self):
        for item in [{'activity': 'command'}, {'activity': 'thinking'}, {'activity': 'private'},
                     {'activity': 'search', 'args': 'private'}, {'activity': ['search']}]:
            with self.subTest(item=item):
                session = self.session()
                session.text.read.side_effect = [item, {'delta': 'bad'}, {'done': True}]
                await session.submit('Test')
                await session.task
                self.assertEqual((await session.next_event())['type'], 'error')
                self.assertEqual(await session.next_event(), {'type': 'closed'})
                self.assertFalse(session.turns)
