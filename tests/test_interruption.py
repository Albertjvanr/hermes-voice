"""Fixture WebSocket regressions, not a physical cough or live-provider test."""
import asyncio
from test_server import Base, PCM
from unittest.mock import patch, AsyncMock
from voice_hermes.call import VoiceCall

class InterruptionTests(Base):
    async def open_call(self, quick=False):
        csrf = await self.login()
        if quick:
            ws = await self.http.ws_connect(self.base + '/ws/voice', headers={'Origin': self.base})
            await ws.send_json({'type': 'hello', 'csrf': csrf, 'mode': 'quick'})
            self.addAsyncCleanup(ws.close)
        else:
            ws = await self.connect(csrf)
        await self.recv_until(ws, lambda m: m['type'] == 'ready')
        s = self.backend.sessions[-1]
        await self.speak(ws)
        await self.recv_until(ws, lambda m: m['type'] == 'transcript')
        return ws, s

    async def probe(self, ws, pid='u2', pcm=PCM):
        await ws.send_json({'type': 'speech_probe', 'probe_id': pid,
                            'heard': {'completed': 'Heard sentence.', 'partial': 'Partially spoken sentence.'}})
        await ws.send_json({'type': 'utterance_start', 'utt_id': pid, 'interrupted': True})
        await ws.send_bytes(pcm)
        await ws.send_json({'type': 'utterance_end', 'utt_id': pid})

    async def test_quick_noise_resumes_without_interrupting_or_losing_completion(self):
        ws, s = await self.open_call(quick=True)
        s.transcripts = ['[coughing]']
        await self.probe(ws)
        m, got = await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        self.assertEqual(m['probe_id'], 'u2')
        self.assertEqual(s.interrupts, 0)
        self.assertEqual(len(s.submits), 1)
        await s.events.put({'type': 'complete', 'text': 'The unfinished answer continues.'})
        _, got = await self.recv_until(ws, lambda m: m['type'] == 'tts_end')
        self.assertTrue(any(m['type'] == '_binary' for m in got))

    async def test_empty_and_short_noise_resume(self):
        ws, s = await self.open_call()
        s.transcripts = ['']
        await self.probe(ws)
        await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        await self.probe(ws, 'u3', b'12')
        await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        self.assertEqual(s.interrupts, 0)

    async def test_quick_meaningful_input_replaces_answer_with_heard_context(self):
        ws, s = await self.open_call(quick=True)
        s.transcripts = ['Actually explain the other topic instead.']
        await self.probe(ws)
        await self.recv_until(ws, lambda m: m['type'] == 'barged')
        self.assertEqual(s.interrupts, 1)
        await s.events.put({'type': 'delta', 'text': 'STALE'})
        await s.events.put({'type': 'complete'})
        for _ in range(100):
            if len(s.submits) == 2: break
            await asyncio.sleep(.01)
        self.assertEqual(len(s.submits), 2)
        text, interrupted = s.submits[-1]
        self.assertTrue(interrupted)
        self.assertIn('Heard sentence.', text)
        self.assertIn('NOT fully heard', text)
        self.assertTrue(text.endswith('Actually explain the other topic instead.'))

    async def test_stop_cancels_without_new_spoken_answer(self):
        ws, s = await self.open_call()
        s.transcripts = ['Stop.']
        await self.probe(ws)
        await self.recv_until(ws, lambda m: m['type'] == 'state' and m['state'] == 'listening')
        self.assertEqual(s.interrupts, 1)
        self.assertEqual(len(s.submits), 1)

    async def test_mute_discards_probe_and_late_stt(self):
        ws, s = await self.open_call()
        s.transcripts = ['change topic']; s.transcribe_delay = [.2]
        await self.probe(ws)
        await ws.send_json({'type': 'mute', 'muted': True})
        await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        await asyncio.sleep(.25)
        self.assertEqual(s.interrupts, 0)
        self.assertEqual(len(s.submits), 1)

    def test_short_meaningful_words_are_not_noise(self):
        for text in ('No', 'Yes', 'Stop', 'Why?', 'change topic', 'continue'):
            self.assertTrue(VoiceCall.meaningful(text), text)
        for text in ('', '...', '[cough]', '(breathing)', 'um'):
            self.assertFalse(VoiceCall.meaningful(text), text)

    async def test_draft_is_actual_recognition_and_never_submitted(self):
        ws, s = await self.open_call(quick=True)
        self.enterContext(patch('voice_hermes.preview.LocalPreview.transcribe', AsyncMock(return_value='A genuine draft')))
        s.transcripts = ['Final corrected words']
        await ws.send_json({'type': 'speech_probe', 'probe_id': 'draft1'})
        await ws.send_json({'type': 'utterance_start', 'utt_id': 'draft1'})
        await ws.send_bytes(PCM * 3)
        m, _ = await self.recv_until(ws, lambda m: m['type'] == 'transcript_draft')
        self.assertEqual(m['text'], 'A genuine draft')
        self.assertEqual(len(s.submits), 1)
        self.assertEqual(s.interrupts, 0)
        await ws.send_json({'type': 'mute', 'muted': True})
        await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')

    async def test_stt_failure_resumes_without_cancel(self):
        ws, s = await self.open_call()
        async def fail(pcm): raise RuntimeError('fixture failure')
        s.transcribe = fail
        await self.probe(ws)
        await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        self.assertEqual(s.interrupts, 0)

    async def test_new_candidate_invalidates_old_recognition(self):
        ws, s = await self.open_call()
        s.transcripts = ['old meaningful words', '']; s.transcribe_delay = [.15, 0]
        await self.probe(ws)
        await asyncio.sleep(.03)
        await self.probe(ws, 'u3')
        m, _ = await self.recv_until(ws, lambda m: m['type'] == 'speech_resume')
        self.assertEqual(m['probe_id'], 'u3')
        await asyncio.sleep(.2)
        self.assertEqual(s.interrupts, 0)
        self.assertEqual(len(s.submits), 1)

    async def test_late_draft_after_mute_is_not_sent(self):
        ws, s = await self.open_call()
        started = asyncio.Event()
        async def delayed(data):
            started.set()
            await asyncio.sleep(.15)
            return 'must not be shown'
        self.enterContext(patch('voice_hermes.preview.LocalPreview.transcribe', AsyncMock(side_effect=delayed)))
        await ws.send_json({'type': 'utterance_start', 'utt_id': 'draft'})
        await ws.send_bytes(PCM * 3)
        await asyncio.wait_for(started.wait(), 1)
        await ws.send_json({'type': 'mute', 'muted': True})
        await asyncio.sleep(.2)
        await ws.send_json({'type': 'ping'})
        _, got = await self.recv_until(ws, lambda m: m['type'] == 'pong')
        self.assertFalse(any(m['type'] == 'transcript_draft' for m in got))

    async def test_choice_is_single_use_normal_conversation_and_stale_is_rejected(self):
        ws, s = await self.open_call(quick=True)
        await s.events.put({'type': 'complete', 'text': 'Would you like a shorter explanation?'})
        choices, _ = await self.recv_until(ws, lambda m: m['type'] == 'conversation_choices' and m['choices'])
        request = {'type': 'conversation_choice', 'turn': choices['turn'], 'text': 'Yes'}
        await ws.send_json(request); await ws.send_json(request)
        await self.recv_until(ws, lambda m: m['type'] == 'choice_rejected')
        for _ in range(50):
            if len(s.submits) == 2: break
            await asyncio.sleep(.01)
        self.assertEqual(s.submits[-1], ('Yes', True))
        self.assertEqual(len(s.submits), 2)
        self.assertEqual(s.approvals, [])

    def test_choices_only_for_direct_yes_no_question(self):
        for text in ('Would you like more detail?', 'Here is the summary. Should I continue?', 'Is that correct?'):
            self.assertTrue(VoiceCall.yes_no_question(text), text)
        for text in ('The choices are yes/no.', 'Would you like tea or coffee?', 'What would you like?',
                     'Example: "Should I continue?"', 'Should I continue? What else?', 'Why is yes/no useful?'):
            self.assertFalse(VoiceCall.yes_no_question(text), text)
