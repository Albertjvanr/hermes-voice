"""Synthetic WebSocket recovery with isolated credentials and fake backend."""
import asyncio, unittest
from test_quick import QuickBase
from test_server import PCM
from aiohttp import WSMsgType

class Recovery(QuickBase):
    async def connect_mode(self,mode='normal',**extra):
        ws=await self.http.ws_connect(self.base+'/ws/voice',headers={'Origin':self.base})
        self.addAsyncCleanup(ws.close)
        hello=dict(type='hello',mode=mode,csrf=self.csrf,recover=True)
        if mode=='normal' and 'resume' not in extra:hello.update(profile='alpha',session_id='sess-a1')
        await ws.send_json({**hello,**extra})
        return ws

    async def opened(self,mode='normal'):
        ws=await self.connect_mode(mode);m=await self.ready(ws)
        self.assertGreater(len(m['resume']),30)
        return ws,m['resume'],self.backend.sessions[-1]

    async def rejoin(self,key,mode='normal',**kwargs):
        ws=await self.connect_mode(mode,resume=key,**kwargs)
        m=await ws.receive_json(timeout=2);self.assertEqual(m['type'],'resumed')
        self.assertNotEqual(key,m['resume']);await ws.send_json({'type':'resume_ack'})
        return ws,m

    async def test_full_drop_while_busy(self):
        ws,key,s=await self.opened();await self.speak(ws);await self.until(lambda:s.submits)
        await s.events.put(dict(type='activity',code='read',command='private'))
        event,_=await self.recv_until(ws,lambda m:m.get('code')=='read');self.assertNotIn('private',str(event))
        await ws.close();await asyncio.sleep(.03);self.assertFalse(s.closed)
        await s.events.put(dict(type='complete',text='A finished answer.'));await asyncio.sleep(.04)
        w,m=await self.rejoin(key,after=event['event_id']);self.assertTrue(m['missed_audio'])
        self.assertEqual([e['text'] for e in m['events'] if e['type']=='transcript'],['A finished answer.'])
        self.assertEqual(len(self.backend.opened),1);self.assertEqual(len(s.submits),1)
        await w.send_json({'type':'ping'});await self.recv_until(w,lambda x:x['type']=='pong')
        bad=await self.connect_mode(resume=key);self.assertEqual((await bad.receive_json())['reason'],'resume_failed')
        await w.send_json({'type':'end'});await self.until(lambda:s.closed)

    async def test_quick_partial(self):
        ws,key,s=await self.opened('quick');await ws.send_json(dict(type='utterance_start',utt_id='u1'));await ws.send_bytes(PCM)
        await ws.close();w,m=await self.rejoin(key,'quick');self.assertTrue(m['partial']);self.assertNotIn('session_id',m)
        await w.send_json(dict(type='utterance_end',utt_id='u1'));await asyncio.sleep(.04);self.assertFalse(s.submits)
        await self.speak(w,'u2');await self.until(lambda:s.submits);self.assertEqual(len(s.submits),1)
        await w.send_json(dict(type='end'));await self.until(lambda:s.closed)

    async def test_approval_and_takeover(self):
        ws,key,s=await self.opened();await self.speak(ws);await self.until(lambda:s.submits)
        await s.events.put(dict(type='approval',request_id='a',choices=['once','deny']));await self.recv_until(ws,lambda e:e['type']=='approval')
        w,m=await self.rejoin(key);self.assertEqual(m['approval']['request_id'],'a');self.assertFalse(s.approvals)
        await w.send_json(dict(type='approval',request_id='a',choice='once'));await self.until(lambda:s.approvals)
        await w.close();w2,m2=await self.rejoin(m['resume']);self.assertIsNone(m2['approval']);self.assertEqual(len(s.approvals),1)
        await w2.send_json(dict(type='end'));await self.until(lambda:s.closed)

    async def test_reject_wrong_binding(self):
        ws,key,s=await self.opened('quick');await ws.close()
        for mode,fields in [('normal',{}),('quick',dict(profile='alpha')),('quick',dict(session_id='sess-a1'))]:
            bad=await self.connect_mode(mode,resume=key,**fields);self.assertEqual((await bad.receive_json())['reason'],'resume_failed');await bad.close()
        self.assertEqual(len(self.backend.sessions),1);await self.clear();await self.until(lambda:s.closed)
        bad=await self.connect_mode('quick',resume=key);self.assertEqual((await bad.receive_json())['reason'],'resume_failed')

    async def test_expiry(self):
        self.cfg.resume_seconds=.18
        ws,key,s=await self.opened();await ws.close();await self.until(lambda:s.closed,1)
        bad=await self.connect_mode(resume=key);self.assertEqual((await bad.receive_json())['reason'],'resume_failed')

    async def test_logout_disconnected(self):
        ws,key,s=await self.opened();await ws.close()
        r=await self.http.post(self.base+'/api/logout',headers={'Origin':self.base,'X-CSRF-Token':self.csrf});self.assertEqual(r.status,200)
        await self.until(lambda:s.closed,1)
    async def test_approval_cannot_outlive_turn(self):
        ws,key,s=await self.opened();await self.speak(ws);await self.until(lambda:s.submits)
        await s.events.put(dict(type='approval',request_id='a',choices=['once','deny']))
        await self.recv_until(ws,lambda e:e['type']=='approval')
        await s.events.put(dict(type='complete',text='Ended.'))
        await self.recv_until(ws,lambda e:e['type']=='tts_end')
        await ws.close();w,m=await self.rejoin(key);self.assertIsNone(m['approval'])
        await w.send_json(dict(type='approval',request_id='a',choice='once'));await asyncio.sleep(.03)
        self.assertFalse(s.approvals);await w.send_json(dict(type='end'))

    async def test_lost_resume_reply_and_unacked_expiry(self):
        self.cfg.resume_seconds=.4
        ws,key,s=await self.opened();await ws.close()
        w=await self.connect_mode(resume=key);await w.receive_json(timeout=1);await w.close()
        w,m=await self.rejoin(key);await w.send_json(dict(type='ping'));await self.recv_until(w,lambda e:e['type']=='pong')
        await w.close();w=await self.connect_mode(resume=m['resume']);await w.receive_json(timeout=1)
        await w.send_json(dict(type='utterance_start',utt_id='u1'));await w.send_bytes(PCM)
        await self.until(lambda:s.closed,1);self.assertFalse(s.submits)

    async def test_cross_sign_in_denied_and_abandon(self):
        from aiohttp import ClientSession,CookieJar
        ws,key,s=await self.opened();await ws.close()
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as other:
            r=await other.post(self.base+'/api/login',json=self.creds(),headers={'Origin':self.base})
            async with other.ws_connect(self.base+'/ws/voice',headers={'Origin':self.base}) as sock:
                await sock.send_json(dict(type='hello',mode='normal',resume=key,csrf=(await r.json())['csrf']))
                self.assertEqual((await sock.receive_json())['reason'],'resume_failed')
        for token,expected in [('wrong',403),(self.csrf,200)]:
            self.assertFalse(s.closed)
            r=await self.http.post(self.base+'/api/voice/end',headers={'Origin':self.base,'X-CSRF-Token':token},json=dict(mode='normal',resume=key))
            self.assertEqual(r.status,expected)
        await self.until(lambda:s.closed,1)

    async def test_offline_overflow_warns_and_keeps_answer(self):
        ws,key,s=await self.opened();await self.speak(ws);await self.until(lambda:s.submits);await ws.close()
        for i in range(55):await s.events.put(dict(type='activity',code='working' if i%2 else 'thinking'))
        await s.events.put(dict(type='complete',text='Final.'));await asyncio.sleep(.1)
        w,m=await self.rejoin(key);self.assertTrue(m['truncated']);self.assertLessEqual(len(m['events']),40)
        self.assertIn('Final.',[e.get('text') for e in m['events']]);await w.send_json(dict(type='end'))

    async def test_mid_transcription_recovers_received_turn_once(self):
        ws,key,s=await self.opened();s.transcribe_delay=[.18]
        await self.speak(ws,'final1');await self.recv_until(ws,lambda e:e.get('code')=='transcribing')
        await ws.close();w,m=await self.rejoin(key)
        self.assertTrue(m['busy']);self.assertEqual(m['received'],'final1')
        await self.until(lambda:s.submits);self.assertEqual(len(s.submits),1)
        await w.send_json(dict(type='end'));await self.until(lambda:s.closed)

    async def test_concurrent_tabs_and_clear_leave_full_untouched(self):
        ws,key,s=await self.opened();await ws.close()
        q,qkey,qs=await self.opened('quick');await q.close()
        extra=await self.connect_mode();self.assertEqual((await extra.receive_json())['reason'],'call_limit')
        await extra.close();await self.clear();await self.until(lambda:qs.closed)
        w,m=await self.rejoin(key);self.assertFalse(s.closed)
        await w.send_json(dict(type='end'));await self.until(lambda:s.closed)

    async def test_choice_rejoin_does_not_repeat(self):
        ws,key,s=await self.opened();await self.speak(ws);await self.until(lambda:s.submits)
        await s.events.put(dict(type='complete',text='Would you like more?'))
        await self.recv_until(ws,lambda e:e['type']=='tts_end');await ws.close()
        w,m=await self.rejoin(key);self.assertIsNotNone(m['choice']);self.assertEqual(len(s.submits),1)
        await w.send_json(dict(type='conversation_choice',text='Yes',turn=m['choice']))
        await self.until(lambda:len(s.submits)==2);await w.close()
        w,m=await self.rejoin(m['resume']);self.assertIsNone(m['choice']);self.assertEqual(len(s.submits),2)
        self.assertFalse(s.approvals);await w.send_json(dict(type='end'))
