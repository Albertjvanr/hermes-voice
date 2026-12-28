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
