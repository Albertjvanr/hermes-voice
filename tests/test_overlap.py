import asyncio,json,unittest,sys,io,wave,os
from pathlib import Path
from unittest.mock import AsyncMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from voice_hermes.talk import Talk
from voice_hermes.config import Config
from voice_hermes.overlap import Stable, signature
from voice_hermes.call import VoiceCall
from voice_hermes.preview import WINDOW
from voice_hermes.stream_audio import decode,parts
from voice_hermes.overlap import quiet
import subprocess,shutil,contextlib


class PCM(unittest.IsolatedAsyncioTestCase):
    def test_tail(self):
        self.assertFalse(quiet(b'\0'*400));self.assertTrue(quiet(b'\0'*7000))
        self.assertFalse(quiet(b'\0'*7000 + b'\x00\x10'*320))
        st=Stable();q='What is the largest ocean?'
        self.assertFalse(st.offer(q,64000,False));self.assertFalse(st.offer(q,75000,False))
        self.assertTrue(st.offer(q,84000,True))
        self.assertEqual(signature('What is an Ocean Current?'),signature('what is an ocean current.'))

    @unittest.skipUnless(shutil.which('ffmpeg'),'local ffmpeg needed')
    async def test_packet_samples_equal_uninterrupted_decode(self):
        mp3=subprocess.check_output(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=f=320:d=3:r=24000','-c:a','libmp3lame','-f','mp3','pipe:1'])
        expected=subprocess.run(['ffmpeg','-loglevel','error','-f','mp3','-i','pipe:0','-ar','24000','-ac','1','-f','s16le','pipe:1'],input=mp3,stdout=-1,check=True).stdout
        async def source():
            for n in range(0,len(mp3),311): yield mp3[n:n+311]
        flags=[]; actual=bytearray()
        async for packet,final in decode(source()):
            flags.append(final)
            with wave.open(io.BytesIO(packet)) as wav:
                self.assertEqual((wav.getnchannels(),wav.getframerate()),(1,24000))
                actual.extend(wav.readframes(wav.getnframes()))
        self.assertGreater(len(flags),1);self.assertEqual(flags,[False]*(len(flags)-1)+[True])
        self.assertTrue(bytes(actual)==expected)

    async def test_no_decoder(self):
        class Fake:
            async def blocks(self,text): yield b'abc';yield b'def'
        with patch('voice_hermes.stream_audio.asyncio.create_subprocess_exec',side_effect=FileNotFoundError):
            self.assertEqual([x async for x in parts(Fake(),'test')],[(b'abcdef',True,'mp3')])

    async def test_no_replay_after_first_packet(self):
        class Fake:
            async def blocks(self,text): yield b'abc'
        async def broken(src):
            yield b'first',False
            raise RuntimeError('cut')
        with patch('voice_hermes.stream_audio.decode',broken):
            packets=parts(Fake(),'test');self.assertEqual(await anext(packets),(b'first',False,'wav'))
            with self.assertRaises(RuntimeError): await anext(packets)

    async def test_cancel_blocked_stream(self):
        started=asyncio.Event();closed=asyncio.Event()
        class Fake:
            async def blocks(self,text):
                try:
                    started.set();yield b'abc';await asyncio.Event().wait()
                finally: closed.set()
        async def consume():
            async for _ in parts(Fake(),'test'): pass
        t=asyncio.create_task(consume());await asyncio.wait_for(started.wait(),3);t.cancel()
        await asyncio.wait_for(asyncio.gather(t,return_exceptions=True),3)
        self.assertTrue(closed.is_set())



class Policy(unittest.TestCase):
    def test_off(self):
        self.assertFalse(Config().talk_prepare);self.assertFalse(Config().talk_stream)
    def test_two_matches(self):
        st=Stable(); self.assertFalse(st.offer('How does a motor work?',100000))
        self.assertTrue(st.offer('How does a motor work?',116000))
        self.assertFalse(st.offer('How does a motor work?',131000))
    def test_no_incomplete_or_sensitive(self):
        for q in ('What are the digits 12345?', 'Can you send my email?', 'How do I power the lights but', 'Okay', 'Do you know my password?', 'Can you create a PDF?'):
            st=Stable();st.offer(q,123000);self.assertFalse(st.offer(q,139000),q)
        st=Stable();st.offer('Why is the ocean blue?',WINDOW-5000);self.assertFalse(st.offer('Why is the ocean blue?',WINDOW+12000))
    def test_match(self):
        self.assertEqual(signature('Why is the sky blue?'),signature('why is the sky blue.'))
        self.assertNotEqual(signature('Do not go'),signature('Do go'))
        self.assertNotEqual(signature('five'),signature('fifty'))
        self.assertNotEqual(signature('US'),signature('us'))


class Spec(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg=Config(talk_only=True,talk_prepare=True,talk_context=False)
        self.s=Talk(self.cfg,'local',[]);self.addAsyncCleanup(self.s.close)
        self.pipe=self.s.extra=AsyncMock(); self.pipe.proc=True
        self.real=self.s.text=AsyncMock();self.real.proc=True
        self.pipe.read.side_effect=[{'delta':'Private.'},{'done':True}]
        self.real.read.side_effect=[{'delta':'Final.'},{'done':True}]
        self.q='What is the capital of Japan?'
    async def test_private_until_match(self):
        self.s.prepare(self.q);await asyncio.sleep(.02)
        self.pipe.send.assert_awaited_once();self.assertEqual(self.s.turns,[]);self.assertTrue(self.s.events.empty())
        await self.s.submit(self.q);await self.s.task;self.real.send.assert_not_called()
        self.assertEqual(self.s.turns,[self.q,'Private.']);self.assertEqual(self.s.events.qsize(),2)
    async def test_new_words(self):
        self.s.prepare(self.q);await asyncio.sleep(.02)
        new=self.q+' Actually I mean Spain.';await self.s.submit(new);await self.s.task
        self.assertEqual(self.s.turns,[new,'Final.']);self.assertEqual((await self.s.next_event())['text'],'Final.')
    async def test_failed_draft(self):
        self.pipe.read.side_effect=ValueError();self.s.prepare(self.q);await asyncio.sleep(.02)
        await self.s.submit(self.q);await self.s.task;self.assertEqual(self.s.turns,[self.q,'Final.'])
    async def test_utterance_identity(self):
        self.s.prepare(self.q,owner=object());await asyncio.sleep(.02)
        await self.s.submit(self.q,owner=object());await self.s.task
        self.assertEqual(self.s.turns,[self.q,'Final.'])

    async def test_unfinished_draft_is_never_played(self):
        gate=asyncio.Event();started=asyncio.Event()
        async def delayed():
            if not started.is_set():
                started.set();return {'delta':'Do not play'}
            await gate.wait();return {'done':True}
        self.pipe.read.side_effect=delayed
        self.s.prepare(self.q);await asyncio.wait_for(started.wait(),1)
        self.assertTrue(self.s.events.empty());self.assertFalse(self.s.turns)
        self.s.discard();await asyncio.sleep(.02)
        self.assertTrue(self.s.events.empty());self.assertFalse(self.s.turns)
        self.pipe.stop.assert_awaited_once()

    async def test_history_changed(self):
        self.s.prepare(self.q);await asyncio.sleep(.02);self.s.turns.extend(['other','response'])
        await self.s.submit(self.q);await self.s.task;self.assertEqual(self.s.turns[-1],'Final.')
    async def test_mute(self):
        self.pipe.read.side_effect=asyncio.Event().wait;self.s.prepare(self.q);await asyncio.sleep(.02)
        c=VoiceCall(AsyncMock(),self.cfg,self.s,None,ready_extra={'mode':'quick'})
        await c._on_text(json.dumps({'type':'mute','muted':True}));await asyncio.sleep(.02)
        self.assertIsNone(self.s.draft);self.assertFalse(self.s.turns);self.assertTrue(self.s.events.empty());self.pipe.stop.assert_awaited()
    async def test_provisional_timeout_cancel(self):
        self.pipe.read.side_effect=asyncio.Event().wait;self.s.prepare(self.q);await asyncio.sleep(.01)
        await self.s.submit(self.q);await self.s.interrupt()
        self.assertFalse(self.s.turns);self.assertEqual((await self.s.next_event())['type'],'complete')

    def quick_call(self):
        ws = self.ws = AsyncMock(closed=False)
        return VoiceCall(ws, self.cfg, self.s, None, ready_extra={'mode': 'quick'})

    async def test_mute_during_final_recognition_keeps_one_confirmed_question(self):
        c = self.quick_call()
        started, finish = asyncio.Event(), asyncio.Event()
        async def recognize(pcm16, sample_rate=16000):
            started.set()
            await finish.wait()
            return self.q
        self.s.transcribe = recognize
        await c._on_text(json.dumps(dict(type='utterance_start', utt_id='one')))
        c._on_audio(bytes(16000))
        self.s.prepare(self.q, owner=c.stable)
        await c._on_text(json.dumps(dict(type='utterance_end', utt_id='one')))
        await asyncio.wait_for(started.wait(), 1)
        await c._on_text(json.dumps(dict(type='mute', muted=True)))
        finish.set()
        await asyncio.wait_for(asyncio.gather(*c.tasks), 1)
        self.assertTrue(c.muted)
        self.assertTrue(c.busy)
        assert self.s.task is not None
        await self.s.task
        self.real.send.assert_awaited_once_with(turns=[self.q], effort=self.s.effort, confirmed=True)
        self.assertEqual(self.s.turns, [self.q, 'Final.'])
        await self.pump(c)
        self.assertFalse(c.busy)
        self.assertEqual(c.tts_q.get_nowait(), (c.turn, 'Final.'))

    async def pump(self, c):
        task = asyncio.create_task(c._events())
        try:
            async with asyncio.timeout(1):
                while c.busy or not self.s.events.empty():
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_mute_mid_capture_drops_partial_speech(self):
        c = self.quick_call()
        self.s.transcribe = AsyncMock(return_value=self.q)
        await c._on_text(json.dumps(dict(type='utterance_start', utt_id='one')))
        c._on_audio(bytes(16000))
        await c._on_text(json.dumps(dict(type='mute', muted=True)))
        await c._on_text(json.dumps(dict(type='utterance_end', utt_id='one')))
        await asyncio.gather(*c.tasks)
        self.s.transcribe.assert_not_awaited()
        self.real.send.assert_not_called()

    async def test_stalled_first_reply_recovers_and_allows_next_question(self):
        c = self.quick_call()
        self.s.FIRST_REPLY_SECONDS = .03
        self.real.read.side_effect = asyncio.Event().wait
        await c._process(0, b'', False, recognized=self.q)
        assert self.s.task is not None
        await asyncio.wait_for(self.s.task, 1)
        await self.pump(c)
        self.real.stop.assert_awaited_once()
        self.assertFalse(c.busy or self.s.closed or self.s.turns or self.s.pending_user)
        self.assertTrue(c.tts_q.empty())
        sent = [x.args[0] for x in self.ws.send_json.await_args_list]
        self.assertEqual(sent[-2]['state'], 'listening')
        self.assertEqual(sent[-1]['type'], 'notice')
        self.real.proc = None
        self.real.read.side_effect = [{'delta':'Next.'}, {'done':True}]
        await self.s.submit('Next question')
        assert self.s.task is not None
        await self.s.task
        self.real.start.assert_awaited_once()
        self.assertEqual(self.s.turns, ['Next question', 'Next.'])

    async def test_stalled_promoted_draft_does_not_retry_or_leak(self):
        self.s.FIRST_REPLY_SECONDS = .03
        self.pipe.read.side_effect = asyncio.Event().wait
        self.s.prepare(self.q)
        await self.s.submit(self.q)
        assert self.s.task is not None
        await asyncio.wait_for(self.s.task, 1)
        self.pipe.stop.assert_awaited_once()
        self.real.send.assert_not_called()
        self.assertIsNone(self.s.adopted)
        self.assertFalse(self.s.turns)
        self.assertTrue((await self.s.next_event())['timed_out'])

    async def test_first_reply_timer_is_not_a_whole_answer_timeout(self):
        self.s.FIRST_REPLY_SECONDS = .03
        async def read():
            if self.real.read.await_count == 1:
                return {'delta': 'First.'}
            await asyncio.sleep(.07)
            return {'done': True}
        self.real.read.side_effect = read
        await self.s.submit(self.q)
        assert self.s.task is not None
        await self.s.task
        self.assertEqual(self.s.turns, [self.q, 'First.'])

    async def test_short_first_sentence_is_spoken_before_next_sentence(self):
        c = self.quick_call()
        c.busy = True
        c.active_turn = c.turn
        self.s.events.put_nowait(dict(type='delta', text='It is Tokyo. The city'))
        pump = asyncio.create_task(c._events())
        try:
            self.assertEqual(await asyncio.wait_for(c.tts_q.get(), .3), (0, 'It is Tokyo.'))
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)

    async def test_lookup_has_a_separate_bounded_budget(self):
        self.s.FIRST_REPLY_SECONDS = .03
        self.s.LOOKUP_SECONDS = .2
        async def lookup():
            if self.real.read.await_count == 1:
                return {'activity': 'search'}
            if self.real.read.await_count == 2:
                await asyncio.sleep(.07)
                return {'activity': 'thinking'}
            if self.real.read.await_count == 3:
                return {'delta': 'Result.'}
            return {'done': True}
        self.real.read.side_effect = lookup
        await self.s.submit(self.q)
        assert self.s.task is not None
        await asyncio.wait_for(self.s.task, 1)
        self.assertEqual(self.s.turns, [self.q, 'Result.'])

    async def test_close_during_recognition_never_submits(self):
        c = self.quick_call()
        async def close_before_return(pcm16, sample_rate=16000):
            c.closing = True
            return self.q
        self.s.transcribe = close_before_return
        await c._process(0, b'fixture', False)
        self.real.send.assert_not_called()
        self.assertFalse(c.busy)
