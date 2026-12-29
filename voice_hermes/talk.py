"""Opt-in Quick Call: independent from gateway sessions, tools and persistent history."""
import asyncio
import base64
import json
import os
import secrets
import tempfile
from pathlib import Path
from .backend import BackendSession, BackendError, pcm16_to_wav
from .talk_worker import MODEL
from .overlap import Draft
from .quick_reads import FRESH
import logging
import time
log = logging.getLogger(__name__)


class Room:
    """Single owner. No gateway IDs. Clear also invalidates writers holding the old list."""
    def __init__(self):
        self.sid = None
        self.turns = []

    def current(self):
        return self.sid

    def set_current(self, sid):
        self.sid = sid

    def retire(self, sid):
        if self.sid == sid:
            self.turns.clear()
            self.turns = []
            self.sid = None

    async def open(self, cfg):
        session = Talk(cfg, self.sid or secrets.token_hex(16), self.turns)
        try:
            await session.start()
            return session
        except BaseException as exc:
            await asyncio.shield(session.close())
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise BackendError('Conversation mode unavailable') from None


class Pipe:
    def __init__(self, cfg, mode, tmp):
        self.cfg, self.mode, self.tmp = cfg, mode, tmp
        self.proc = None
        self.lock = asyncio.Lock()

    async def start(self):
        env = {k:v for k,v in os.environ.items() if k in ('HOME','PATH','USER','LANG','TMPDIR','LC_ALL')}
        env.update(VOICE_HERMES_QUICK_MODEL=MODEL, TALK_PY=self.cfg.worker_python, TALK_CONTEXT='1' if self.cfg.talk_context else '0',
                   TALK_TMP=self.tmp, VOICE_HERMES_REPO=str(self.cfg.repo))
        opening = asyncio.create_task(asyncio.create_subprocess_exec(
            self.cfg.worker_python, '-I', str(Path(__file__).with_name('talk_worker.py')), self.mode,
            env=env, cwd=str(self.cfg.repo), stdin=-1, stdout=-1, stderr=asyncio.subprocess.DEVNULL,limit=256*1024))
        try:
            self.proc = await asyncio.shield(opening)
        except asyncio.CancelledError:
            self.proc = await opening
            raise
        hello = await asyncio.wait_for(self.read(),20)
        if hello.get('ready') != self.mode or (self.mode=='text' and hello.get('model')!=MODEL):
            raise BackendError('wrong route')

    async def send(self, **fields):
        self.proc.stdin.write((json.dumps(fields)+'\n').encode())
        await self.proc.stdin.drain()

    async def read(self):
        return json.loads(await self.proc.stdout.readline())

    async def stop(self):
        p, self.proc = self.proc, None
        if p is None: return
        if p.returncode is None:
            try: p.terminate()
            except ProcessLookupError: pass
        try: await asyncio.wait_for(p.wait(),2)
        except asyncio.TimeoutError:
            try: p.kill()
            except ProcessLookupError: pass
            await p.wait()


class Talk(BackendSession):
    FIRST_REPLY_SECONDS = 12.0
    LOOKUP_SECONDS = 30.0

    def __init__(self, cfg, sid, turns):
        self.session_id, self.turns = sid, turns
        self.effort = cfg.talk_effort
        self.tmp = tempfile.TemporaryDirectory(prefix='quick-speech-')
        self.speech = Pipe(cfg,'speech',self.tmp.name)
        self.text = Pipe(cfg,'text',self.tmp.name)
        self.extra = Pipe(cfg,'text',self.tmp.name) if cfg.talk_only and cfg.talk_prepare else None
        self.draft = self.adopted = None
        self.retiring = set()
        self.events = asyncio.Queue()
        self.task = None
        self.closed = False
        self.pending_user = None

    async def start(self):
        if self.effort not in ('low','high'): raise BackendError('unsupported effort')
        async with asyncio.TaskGroup() as group:
            for pipe in (self.text,self.speech): group.create_task(pipe.start())

            if self.extra: group.create_task(self.extra.start())

    def prepare(self,text,*,owner=None):
        if (FRESH.search(text) or not self.extra or self.closed or self.draft or self.adopted or self.retiring
                or self.pending_user or self.task and not self.task.done()): return
        self.draft = Draft(self.extra,self.turns,text,self.effort,owner)
        log.info('overlap prepared')

    def discard(self):
        draft,self.draft = self.draft,None
        if draft:
            job=asyncio.create_task(draft.retire())
            self.retiring.add(job)
            def reaped(t):
                self.retiring.discard(t)
                if not t.cancelled() and t.exception() is not None:
                    # Never reuse a worker whose stream could still be in flight.
                    self.closed=True
                    self.events.put_nowait(dict(type='closed'))
            job.add_done_callback(reaped)
            log.info('overlap discarded')

    async def _promote(self, draft, text, timer):
        answer=''
        while True:
            delta=await draft.queue.get()
            if delta is None: break
            if delta.strip() and timer.when() is not None:
                timer.reschedule(None)
            answer+=delta
            self.events.put_nowait(dict(type='delta',text=delta))
        if draft.failed:
            if not answer:
                return await self._answer(text, timer)
            self.closed=True
            self.events.put_nowait(dict(type='closed'))
            return
        self.pending_user=None
        self.turns[:]=(self.turns+[text,answer])[-24:]
        self.events.put_nowait(dict(type='complete',text=answer))

    async def _release_adopted(self):
        if self.adopted:
            draft,self.adopted=self.adopted,None
            await draft.retire()

    async def transcribe(self, pcm16, sample_rate=16000):
        async with self.speech.lock:
            if self.closed: raise BackendError('ended')
            try:
                async with asyncio.timeout(60):
                    if not self.speech.proc: await self.speech.start()
                    await self.speech.send(wav=base64.b64encode(pcm16_to_wav(pcm16,sample_rate)).decode())
                    return (await self.speech.read())['transcript']
            except BaseException as exc:
                await self.speech.stop()
                if isinstance(exc,asyncio.CancelledError): raise
                raise BackendError('speech unavailable') from None

    async def next_event(self):
        return await self.events.get()

    async def approve(self, request_id, choice):
        raise BackendError('no approvals during conversation')

    async def submit(self,text,interrupted=False,voice_context=None,*,owner=None):
        if self.closed or (self.task and not self.task.done()) or voice_context is not None:
            raise BackendError('cannot submit')
        # A pause can split a question from its qualifier. Keep only the unfinished
        # user side, never speculative assistant output; restrict it to this call.
        if interrupted and self.pending_user:
            text = ('Previous unfinished user speech: ' + self.pending_user[-3500:] +
                    '\nLatest speech (corrections take precedence): ' + text)[-12000:]
        self.pending_user = text
        if self.draft and not FRESH.search(text) and self.draft.owner is owner and not interrupted and self.draft.matches(self.turns,text):
            self.adopted,self.draft=self.draft,None
            log.info('overlap accepted lead_ms=%d',(time.monotonic()-self.adopted.started)*1000)
            self.task=asyncio.create_task(self._run_turn(text, self.adopted))
            def settled(task):
                if not task.cancelled() and self.task is task and self.adopted:
                    self.draft,self.adopted=self.adopted,None
                    if self.draft.failed: self.discard()
                    else: self.draft=None
            self.task.add_done_callback(settled)
        else:
            self.discard()
            self.task=asyncio.create_task(self._run_turn(text))

    async def _run_turn(self, text, draft=None):
        # One deadline across draft promotion and fallback. No automatic resubmit.
        try:
            async with asyncio.timeout(self.FIRST_REPLY_SECONDS) as timer:
                if draft is not None:
                    await self._promote(draft, text, timer)
                else:
                    await self._answer(text, timer)
        except TimeoutError:
            log.warning('Quick Call first reply timed out')
            self.pending_user = None
            # Never let a late reply enter the next turn's stream.
            try:
                await self._release_adopted()
                await self.text.stop()
            except Exception:
                self.closed = True
                self.events.put_nowait(dict(type='closed'))
                return
            self.events.put_nowait(dict(type='complete', text='', timed_out=True))

    async def _answer(self, text, timer):
        try:
            async with asyncio.timeout(60):
                if not self.text.proc: await self.text.start()
                await self.text.send(turns=self.turns+[text],effort=self.effort,confirmed=True)
                answer=''
                looking_up=False
                lookup_deadline = asyncio.get_running_loop().time() + self.LOOKUP_SECONDS
                while True:
                    msg=await self.text.read()
                    if not isinstance(msg,dict): raise BackendError('unexpected output')
                    if set(msg)=={'activity'} and not answer:
                        # Only the confirmed text pipe can report a paired broker lifecycle.
                        code=msg['activity']
                        allowed=('thinking','lookup_failed') if looking_up else ('weather','search','calculate','exchange')
                        if code not in allowed: raise BackendError('unexpected activity')
                        looking_up=not looking_up
                        if looking_up:
                            timer.reschedule(lookup_deadline)
                        self.events.put_nowait(dict(type='activity',code=code))
                        continue
                    if looking_up: raise BackendError('unfinished lookup')
                    if set(msg)=={'done'} and msg['done'] is True and answer.strip():
                        self.pending_user = None
                        self.turns[:]=(self.turns+[text,answer])[-24:]
                        self.events.put_nowait(dict(type='complete',text=answer))
                        return
                    if set(msg)!={'delta'} or not isinstance(msg['delta'],str):
                        raise BackendError('unexpected output')
                    if msg['delta'].strip() and timer.when() is not None:
                        timer.reschedule(None)
                    answer+=msg['delta']
                    self.events.put_nowait(dict(type='delta',text=msg['delta']))
        except Exception:
            self.closed=True
            self.events.put_nowait(dict(type='error',message='conversation interrupted'))
            self.events.put_nowait(dict(type='closed'))

    async def interrupt(self):
        self.discard()
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            await self._release_adopted()
            await self.text.stop()  # discard the entire outstanding stream before reuse
            self.events.put_nowait(dict(type='complete',text=''))

    async def close(self):
        self.closed=True
        self.pending_user = None
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        self.discard()
        await self._release_adopted()
        await asyncio.gather(*self.retiring,return_exceptions=True)
        if self.extra: await self.extra.stop()
        await asyncio.gather(self.speech.stop(),self.text.stop())
        self.tmp.cleanup()
