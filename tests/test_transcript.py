"""Formatting belongs to the transcript, not to either speech transport."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fakes import FakeSession, FakeTts
from test_latency import Ws, settle
from voice_hermes.call import VoiceCall
from voice_hermes.config import Config
from voice_hermes.talk import Talk
from voice_hermes.tts import SentenceChunker, speakable


REPLY = ('Both routes are worth considering.\n\n## **Coast**\n'
         '- **Time:** 2.5 hours\n- **Guide:** [Map](https://maps.example/a?b=1)\n'
         '---\n\n**Pass**\n* **Low:** -3°C\n• **Pack:** warm clothes.\n'
         '```sh\nnot for speech. Never speak this either.\n```\n'
         '1. Check conditions.\n2) Leave early.\nHTTPS://EXAMPLE.COM/x www.example.org')


class Speech(unittest.TestCase):
    def test_a_year_and_minus_sign_are_not_list_markup(self):
        c = SentenceChunker()
        text = '2026. The difference is 3 - 2 = 1.'
        self.assertEqual(' '.join(c.feed(text) + c.flush()), text)

    def test_complete_and_fragmented_markdown(self):
        expected = 'Both routes are worth considering Coast Time: 2.5 hours Guide: Map Pass Low: -3°C Pack: warm clothes Check conditions Leave early'
        for width in (1, 7, len(REPLY)):
            with self.subTest(width=width):
                chunker = SentenceChunker()
                chunks = []
                for i in range(0, len(REPLY), width):
                    chunks.extend(chunker.feed(REPLY[i:i+width]))
                chunks.extend(chunker.flush())
                self.assertTrue(all(chunks))
                self.assertEqual(' '.join(chunks).replace('. ', ' ').rstrip('.'), expected)
                self.assertEqual(chunker.flush(), [])

    def test_no_markup_only_audio_or_dangerous_targets(self):
        for line in ('---', '* * *', '___', '═══', '———', '###', '•', '```js\nsecret()',
                     '<img src=x onerror=bad()>', '<https://example.org/x>', 'www.example.org'):
            with self.subTest(line=line):
                self.assertEqual(speakable(line), '')
        self.assertEqual(speakable('See [notes](javascript:alert(1)) and **tips**.'), 'See notes and tips.')
        self.assertEqual(speakable('Yes, it’s -3.5°C at 08:30.'), 'Yes, it’s -3.5°C at 08:30.')

    def test_early_delivery_and_reset_after_an_unclosed_fence(self):
        c = SentenceChunker()
        self.assertEqual(c.feed('The first sentence is ready now. **Next'), ['The first sentence is ready now.'])
        self.assertEqual(c.feed('**\n```py\nprivate details in the code. '), [])
        self.assertEqual(c.flush(), ['Next'])
        self.assertEqual(c.feed('Okay.'), [])
        self.assertEqual(c.flush(), ['Okay.'])

    def test_split_labels_hidden_blocks_and_separators(self):
        text = ('### 1. **North**\n- [Dr. Gray](https://example.org/a) — 2 km\n'
                '<script>bad.\nsecret()</script><style>.bad {}</style>\n'
                '---\nSee example.org/docs and **South**.')
        c = SentenceChunker()
        chunks = [chunk for char in text for chunk in c.feed(char)] + c.flush()
        self.assertEqual(' '.join(chunks).replace('. ', ' '), 'North Dr Gray 2 km See and South.')
        self.assertEqual(speakable('2 < 3 and 4 > 1.'), '2 < 3 and 4 > 1.')
        self.assertEqual(speakable('Details at https://example.org/abc.'), 'Details at')
        self.assertEqual(speakable('North\n—\nSouth'), 'North South')


class Pipeline(unittest.IsolatedAsyncioTestCase):
    async def test_partial_markup_stays_in_its_turn(self):
        for stop in ('barge', 'error'):
            with self.subTest(stop=stop):
                session = FakeSession('alpha', 'fixture')
                call = VoiceCall(Ws(), Config(), session, FakeTts())
                call.busy = True
                pump = asyncio.create_task(call._events())
                try:
                    session.events.put_nowait({'type': 'delta', 'text': '**Stale**\n```py\n'})
                    await settle()
                    if stop == 'barge':
                        await call.barge()
                        session.events.put_nowait({'type': 'complete', 'text': 'stale'})
                        await call.drained.wait()
                    else:
                        with self.assertLogs('voice_hermes.call', level='WARNING'):
                            session.events.put_nowait({'type': 'error', 'message': 'fixture'})
                            await settle()
                    call.turn += 1
                    await call._process(call.turn, b'', False, recognized='Again.')
                    session.events.put_nowait({'type': 'complete', 'text': '**Fresh**.'})
                    await settle()
                    self.assertEqual(call.tts_q.get_nowait(), (call.turn, 'Fresh.'))
                finally:
                    pump.cancel()
                    await asyncio.gather(pump, return_exceptions=True)

    async def test_raw_history_clean_synthesis_and_single_completion(self):
        for quick in (False, True):
            with self.subTest(quick=quick):
                cfg = Config(talk_only=True, talk_stream=True)
                tts = FakeTts()
                tts.blocks = AsyncMock()  # select the streaming first-sentence path
                if quick:
                    session = Talk(cfg, 'fixture', [])
                    session.text = AsyncMock(proc=True)
                    session.text.read.side_effect = [{'delta': REPLY[:38]}, {'delta': REPLY[38:]}, {'done': True}]
                    await session.submit('Compare routes.')
                    await session.task
                    self.assertEqual(session.turns, ['Compare routes.', REPLY])
                else:
                    session = FakeSession('alpha', 'fixture')
                    session.events.put_nowait({'type': 'complete', 'text': REPLY})
                call = VoiceCall(Ws(), cfg, session, tts, ready_extra={'mode': 'quick'} if quick else {})
                call.busy = True
                call.turn = 1
                stream = []

                async def packets(engine, text):
                    stream.append(text)
                    yield b'fixture', True, 'wav'

                with patch('voice_hermes.call.parts', packets):
                    tasks = [asyncio.create_task(fn()) for fn in (call._events, call._speaker, call._sender)]
                    try:
                        await settle(100)
                        messages = [m for k, m in call.ws.out if k == 'j']
                        self.assertEqual([m['text'] for m in messages if m['type'] == 'transcript'], [REPLY])
                        self.assertEqual(messages[-1]['type'], 'tts_end')
                        self.assertEqual(len(stream), int(quick))
                        spoken = ' '.join(stream + tts.spoken)
                        self.assertEqual(spoken.count('Both routes'), 1)
                        self.assertIn('Map', spoken)
                        self.assertIn('Leave early', spoken)
                        self.assertNotRegex(spoken, r'[*#`\[\]•]|---|example|EXAMPLE|not for speech')
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        await session.close()
