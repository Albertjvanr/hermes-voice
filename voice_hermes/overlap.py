"""One call-private provisional response per eligible utterance. Never commits or plays."""
import asyncio
import re
import time
from .preview import WINDOW


def signature(text):
    # Speech has no title case. Keep acronym and mixed-case tokens, internal
    # punctuation, negatives and number forms distinct; do not use fuzzy matching.
    text = ' '.join(text.split()).rstrip('.?!')
    return re.sub(r'\b[A-Z][a-z]+\b',lambda m:m[0].lower(),text)


def quiet(pcm):
    # Require 200 ms of low-energy frames rather than two previews of unfinished words.
    if len(pcm)<6400: return False
    samples=memoryview(pcm)[-6400:].cast('h')
    return all(sum(x*x for x in samples[i:i+320]) < 320*450**2 for i in range(0,len(samples),320))


class Stable:
    def __init__(self):
        self.last = None
        self.used = False

    def offer(self, text, size, paused=True):
        key = signature(text)
        equal, self.last = key == self.last, key
        if self.used or not paused or not equal or size > WINDOW or not 4 <= len(key.split()) <= 48:
            return False
        if not re.match(r'^(what|where|which|why|when|who|how|explain|tell me|is|does|are)\b',key):
            return False
        if re.search(r'[\d@:/]|\b(secret|password|passcode|pin|account|api|address|my|send|pdf|email|call|delete|turn|switch|generate|create|schedule|cancel|unlock|transfer|pay|buy)\b',key,re.I):
            return False
        if re.search(r'\b(but|and|if|or|because|unless|when|the|to|a|about|of|except|only|not|with)$',key,re.I):
            return False
        self.used = True
        return True


class Draft:
    def __init__(self, pipe, history, text, effort, owner):
        self.owner = owner
        self.pipe, self.history, self.key = pipe, history.copy(), signature(text)
        self.queue = asyncio.Queue()
        self.failed = False
        self.started = time.monotonic()
        self.task = asyncio.create_task(self._generate(text,effort))

    async def _generate(self,text,effort):
        # Private deltas only. No approval, TTS, history, real event queue or tool dispatch.
        try:
            async with asyncio.timeout(15):
                if not self.pipe.proc: await self.pipe.start()
                await self.pipe.send(turns=self.history+[text],effort=effort)
                length=0
                while True:
                    item=await self.pipe.read()
                    if item=={'done':True} and length:
                        self.queue.put_nowait(None)
                        return
                    if set(item)!={'delta'} or not isinstance(item['delta'],str) or not item['delta']:
                        raise ValueError('invalid stream')
                    length+=len(item['delta'])
                    if length>12000: raise ValueError('overflow')
                    self.queue.put_nowait(item['delta'])
        except Exception:
            self.failed=True
            self.queue.put_nowait(None)

    def matches(self,history,text):
        return (not self.failed and not self.task.cancelled() and time.monotonic()-self.started<15
                and self.history==history and self.key==signature(text))

    async def retire(self):
        unfinished=not self.task.done()
        if unfinished: self.task.cancel()
        await asyncio.gather(self.task,return_exceptions=True)
        if unfinished or self.failed or self.task.cancelled():
            await self.pipe.stop()
