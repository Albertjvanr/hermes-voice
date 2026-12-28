"""One logical call, one current transport, bounded reconnect window. No input replay."""
import asyncio
import secrets
import time
from collections import deque
from aiohttp import WSMsgType
from types import SimpleNamespace

STOP=SimpleNamespace(type=WSMsgType.CLOSED)


class Lease:
    def __init__(self,call,mode):
        self.call=call
        self.mode=mode
        self.key=secrets.token_urlsafe(32)
        self.pending=None
        self.ws=call.ws
        self.closed=False
        self.deadline=None
        self.changed=asyncio.Event()
        self.lock=asyncio.Lock()
        self.released=asyncio.Event()
        self.event_id=0
        self.events=deque(maxlen=40)
        self.clipped=0
        self.partial=False
        self.received=None
        self.approvals={}
        self.active=False
        self.audio_turn=None
        self.skip_audio=None
        self.audio_socket=None
        self.last=time.monotonic()
        self.task=None
        self.last_step=None

    def matches(self,sid,mode,key):
        return (not self.closed and not self.call.closing and not self.call.end_reason
                and self.call.auth_sid==sid and mode==self.mode and isinstance(key,str)
                and key.isascii() and len(key)==43 and self.call.auth_ok()
                and (self.deadline is None or time.monotonic()<self.deadline)
                and (secrets.compare_digest(key,self.key) or (self.pending and secrets.compare_digest(key,self.pending))))

    def detach(self,ws):
        if ws is not self.ws or ws is None:return
        self.ws=None
        self.released.set()
        self.audio_socket=None
        if self.deadline is None:
            self.deadline=min(self.last+3,time.monotonic())+self.call.cfg.resume_seconds
        c=self.call
        if c.utt is not None:
            self.partial=True
            c.utt=None
            if c.preview_task: c.preview_task.cancel()
            if c.prepare:c.sess.discard()
        if c.probe and (not c.probe_task or c.probe_task.done()):
            c.probe=None
            if c.probe_watch:c.probe_watch.cancel()
        self.changed.set()

    async def rejoin(self,ws,sid,mode,hello):
        async with self.lock:
            key=hello.get('resume')
            if not self.matches(sid,mode,key):return None
            old=self.ws
            self.detach(old)
            if self.deadline is not None and time.monotonic()>=self.deadline:return None
            if key==self.pending:self.key=key
            self.pending=secrets.token_urlsafe(32)
            self.ws=ws
            self.released=done=asyncio.Event()
            self.last=time.monotonic()
            c=self.call
            after=hello.get('after',0)
            if type(after)!=int or after<0 or after>self.event_id:after=0
            missed=bool(self.audio_turn==c.turn and (hello.get('playing') or hello.get('audio_seq',0)!=c.seq))
            if missed:self.skip_audio=c.turn
            truncated=after<self.clipped or bool(self.events and self.events[0]['event_id']>after+1)
            snapshot=dict(truncated=truncated,type='resumed',resume=self.pending,turn=c.turn,busy=c.busy or self.active,
                          received=self.received,partial=self.partial,missed_audio=missed,audio_seq=c.seq,
                          events=[x for x in self.events if x['event_id']>after],
                          approval=next((x for k,x in self.approvals.items() if k in c.pending_approvals and x['turn']==c.turn),None),
                          choice=c.pending_choice,event_id=self.event_id)
            try:
                await asyncio.wait_for(ws.send_json(snapshot),2)
            except (OSError,TimeoutError,RuntimeError):
                self.detach(ws)
            self.changed.set()
            return done

    async def receive(self,timeout):
        while not self.closed:
            self.changed.clear()
            remaining=None if self.deadline is None else self.deadline-time.monotonic()
            if remaining is not None and remaining<=0:break
            ws=self.ws
            if ws is None:
                try: await asyncio.wait_for(self.changed.wait(),remaining)
                except TimeoutError:break
                continue
            try:
                msg=await ws.receive(timeout=min(timeout,remaining) if remaining is not None else timeout)
            except (OSError,TimeoutError,RuntimeError):
                self.detach(ws);continue
            if ws is not self.ws:continue
            if msg.type not in (WSMsgType.TEXT,WSMsgType.BINARY):
                self.detach(ws);continue
            self.last=time.monotonic()
            if self.deadline is not None and self.last>=self.deadline: break
            if self.pending:
                if msg.type!=WSMsgType.TEXT: continue
                import json
                try: control=json.loads(msg.data)
                except ValueError:continue
                if not isinstance(control,dict):continue
                if control.get('type')=='end':return msg
                if control.get('type')!='resume_ack':continue
                self.key,self.pending=self.pending,None
                self.partial=False
                self.deadline=None
                continue
            return msg
        return STOP

    async def close(self):
        if self.closed:return
        self.closed=True
        ws=self.ws
        self.detach(ws)
        self.changed.set()
        if ws is not None and not ws.closed:
            try:await asyncio.wait_for(ws.close(),1)
            except (OSError,TimeoutError,RuntimeError):pass

    async def send_json(self,m):
        async with self.lock:
            kind=m['type']
            ws=self.ws
            if kind=='ready':m={**m,'resume':self.key}
            elif kind=='approval':self.approvals[m['request_id']]=m
            elif kind=='approval_resolved':self.approvals.pop(m['request_id'],None)
            elif kind=='tts':
                self.audio_turn=m['turn']
                if ws is None:self.skip_audio=self.audio_turn
                self.audio_socket=ws if self.skip_audio!=self.audio_turn else None
                if self.audio_socket is None:return
            elif kind in ('transcript','activity','state','tts_end','barged','error'):
                if kind=='activity':
                    step=(m['turn'],m['code'])
                    if step==self.last_step:return
                    self.last_step=step
                if kind=='state':self.active=m.get('state')=='thinking'
                if kind in ('tts_end','barged','error'):self.active=False
                self.event_id+=1
                m={**m,'event_id':self.event_id}
                # Bound in-memory catch-up, never retain audio, draft captions or approval contents here.
                saved=dict(m)
                if len(saved.get('text',''))>12000:
                    self.clipped=self.event_id
                    saved['text']=saved['text'][:12000]+'…'
                self.events.append(saved)
                while sum(len(e.get('text','')) for e in self.events)>26000:self.events.popleft()
            if ws is not None:
                try:await asyncio.wait_for(ws.send_json(m),2)
                except (TimeoutError,OSError,RuntimeError):self.detach(ws)

    async def send_bytes(self,data):
        async with self.lock:
            ws=self.ws
            if ws is not None and self.audio_socket is ws:
                try:await asyncio.wait_for(ws.send_bytes(data),2)
                except (TimeoutError,OSError,RuntimeError):self.detach(ws)
