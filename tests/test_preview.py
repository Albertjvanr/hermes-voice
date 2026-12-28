import asyncio
from unittest.mock import AsyncMock, patch
from test_server import Base, PCM

class PreviewTests(Base):
    async def asyncSetUp(self):
        self.preview = AsyncMock(return_value='local words')
        self.enterContext(patch('voice_hermes.preview.LocalPreview.transcribe', self.preview))
        await super().asyncSetUp()

    async def start(self, quick=False):
        csrf = await self.login()
        if quick:
            ws = await self.http.ws_connect(self.base+'/ws/voice',headers={'Origin':self.base})
            await ws.send_json({'type':'hello','csrf':csrf,'mode':'quick'})
            self.addAsyncCleanup(ws.close)
        else:
            ws = await self.connect(csrf)
        await self.recv_until(ws,lambda m:m['type']=='ready')
        await ws.send_json({'type':'utterance_start','utt_id':'p1'})
        return ws, self.backend.sessions[-1]

    async def check_mode(self,quick):
        ws,s = await self.start(quick)
        s.transcripts=['final only']
        for i in range(2):
            self.preview.return_value = 'local words '+str(i)
            await ws.send_bytes(PCM[:16000])
            m,_=await self.recv_until(ws,lambda m:m['type']=='transcript_draft')
            self.assertEqual((m['text'],m['utt_id']),(self.preview.return_value,'p1'))
            self.assertEqual(s.transcripts,['final only'])
            self.assertFalse(s.submits)
        await ws.send_json({'type':'utterance_end','utt_id':'p1'})
        m,_=await self.recv_until(ws,lambda m:m['type']=='transcript')
        self.assertEqual(m['text'],'final only')
        self.assertEqual(s.submits,[('final only',False)])

    async def test_normal(self): await self.check_mode(False)
    async def test_quick(self): await self.check_mode(True)

    async def test_bounded_latest_window_no_backlog(self):
        ws,s = await self.start()
        gate = asyncio.Event()
        async def slow(data):
            await gate.wait()
            return 'local'
        self.preview.side_effect=slow
        for _ in range(12): await ws.send_bytes(PCM)
        await ws.send_json({'type':'ping'})
        await self.recv_until(ws,lambda m:m['type']=='pong')
        self.assertEqual(self.preview.await_count,1)
        gate.set()
        await self.recv_until(ws,lambda m:m['type']=='transcript_draft')
        await ws.send_bytes(PCM)
        await asyncio.sleep(.04)
        self.assertLessEqual(len(self.preview.await_args.args[0]),len(PCM)*8)
        self.assertEqual(self.preview.await_count,2)

    async def test_failed_preview_preserves_final(self):
        self.preview.side_effect=RuntimeError('unavailable')
        ws,s=await self.start()
        await ws.send_bytes(PCM)
        await asyncio.sleep(.02)
        await ws.send_json({'type':'utterance_end','utt_id':'p1'})
        m,got=await self.recv_until(ws,lambda m:m['type']=='transcript')
        self.assertEqual(m['text'],'hello there')
        self.assertFalse(any(m['type']=='transcript_draft' for m in got))
