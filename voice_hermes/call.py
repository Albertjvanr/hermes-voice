"""One live voice call over a WebSocket: turns, barge-in, TTS streaming, approvals, heartbeat."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from aiohttp import WSMsgType, web

from .backend import BackendError
from .preview import STEP, WINDOW
from .overlap import Stable, signature, quiet
from .stream_audio import parts
from .talk import Talk
import contextlib
from .tts import SentenceChunker

log = logging.getLogger("voice_hermes.call")
CHOICES = ("once", "session", "always", "deny")


class VoiceCall:
    MAX_SYNTH = 2  # outstanding audio tasks incl. the one being delivered

    def __init__(self, ws: web.WebSocketResponse, cfg, session, tts, auth_ok=None, auth_sid=None, ready_extra=None, preview=None):
        self.ws, self.cfg, self.sess, self.tts = ws, cfg, session, tts
        self.cleaned = asyncio.Event()  # set only once the backend session is really released (cleanup finished)
        self.ready_extra = dict(ready_extra or {})  # e.g. mode/label for Quick Call; never conversation ids
        self.auth_ok = auth_ok or (lambda: True)  # re-validated for the whole call, not only at the handshake
        self.auth_sid = auth_sid
        self.end_reason = None
        self.turn = 0  # bumped on every utterance and every barge-in; older work is stale
        self.muted = False
        self.utt: bytearray | None = None
        self.utt_id = None
        self.utt_interrupted = False
        self.interrupted_next = False
        self.busy = False  # a submitted turn has not completed yet
        self.draining = False  # we interrupted it; ignore its remaining events until it completes
        self.drained = asyncio.Event()
        self.drained.set()
        self.chunker = SentenceChunker()
        self.tts_q: asyncio.Queue = asyncio.Queue()
        self.send_q: asyncio.Queue = asyncio.Queue()
        self.synth_slots = asyncio.Semaphore(self.MAX_SYNTH)
        self.synth_tasks: set = set()  # every live synthesis task this call owns
        self.held: set = set()  # tasks holding a slot until delivered/dropped
        self.submit_t = None
        self.first_delta_logged = False
        self.first_sentence_logged = False
        self.first_audio_logged = False
        self.pending_approvals: dict = {}
        self.tasks: set = set()
        self.seq = 0
        self.closing = False
        self.probe = None
        self.probe_task = None
        self.probe_watch = None
        self.preview = preview
        self.preview_task = None
        talk = cfg.talk_only and self.ready_extra.get('mode')=='quick' and isinstance(session,Talk)
        self.quick_conversation = talk
        self.prepare = talk and cfg.talk_prepare
        self.stream_first = talk and cfg.talk_stream and hasattr(tts,'blocks')
        self.preview_step = 9600 if self.prepare else STEP
        self.preview_after = self.preview_step
        self.stable = Stable()
        self.pending_choice = None

    # -- outbound ---------------------------------------------------------------------------
    async def send(self, **msg) -> None:
        if not self.ws.closed:
            try:
                await self.ws.send_json(msg)
            except ConnectionError:
                pass

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    # -- main loop --------------------------------------------------------------------------
    async def run(self) -> str:
        # Quick Call never tells the browser its conversation id: it is not a topic and the browser cannot choose it.
        ids = {} if self.ready_extra.get("mode") == "quick" else {"session_id": self.sess.session_id}
        await self.send(type="ready", **ids, **self.ready_extra)
        pump = asyncio.create_task(self._events())
        speaker = asyncio.create_task(self._speaker())
        sender = asyncio.create_task(self._sender())
        watch = asyncio.create_task(self._auth_watch())
        reason = "ended"
        try:
            while True:
                try:
                    msg = await self.ws.receive(timeout=self.cfg.heartbeat_timeout)
                except asyncio.TimeoutError:
                    reason = "heartbeat_timeout"
                    await self.send(type="closed", reason=reason)
                    break
                if not self.auth_ok():
                    await self.terminate("auth_expired")
                    break
                if msg.type == WSMsgType.TEXT:
                    if len(msg.data) > self.cfg.max_ws_message:
                        reason = "message_too_large"
                        break
                    if await self._on_text(msg.data) == "end":
                        break
                elif msg.type == WSMsgType.BINARY:
                    self._on_audio(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    reason = "client_closed"
                    break
        finally:
            # Shielded: the handler may itself be cancelled when the peer vanishes, and the backend
            # session (and its gateway socket) must still be released exactly once.
            await asyncio.shield(self._cleanup((pump, speaker, sender, watch)))
        return self.end_reason or reason

    async def terminate(self, reason: str) -> None:
        """Server-side end of the call (sign-out, auth expiry, conflict): tell the client why, then close."""
        if self.end_reason is None:
            self.end_reason = reason
        await self.send(type="closed", reason=reason)
        try:
            await self.ws.close()
        except Exception:
            pass

    async def _auth_watch(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.auth_check_interval)
            if not self.auth_ok():
                await self.terminate("auth_expired")
                return

    async def _cleanup(self, extra) -> None:
        self.closing = True
        self.turn += 1
        self._cancel_synth()
        tasks = (*extra, *self.tasks, *self.synth_tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self.busy and not self.draining:  # interrupt only a turn this call owns
                await asyncio.wait_for(self.sess.interrupt(), 3)
        except Exception:
            log.warning("interrupt on close failed")
        try:
            await self.sess.close()
        except Exception:
            log.exception("backend close failed")
        finally:
            self.cleaned.set()

    # -- inbound ----------------------------------------------------------------------------
    async def _on_text(self, raw: str):
        import json
        try:
            m = json.loads(raw)
            kind = m["type"]
        except (ValueError, KeyError, TypeError):
            await self.send(type="error", message="bad message")
            return None
        if kind == "ping":
            await self.send(type="pong")
        elif kind == "mute":
            self.muted = bool(m.get("muted"))
            if self.muted:
                if self.prepare: self.sess.discard()
                self.utt = None  # discard any half-captured utterance
                if self.preview_task and not self.preview_task.done():
                    self.preview_task.cancel()
                await self._resume_probe()
        elif kind == "speech_probe":
            await self._start_probe(m)
        elif kind == "conversation_choice":
            if self.pending_choice is None or m.get("turn") != self.pending_choice or m.get("text") not in ("Yes", "No"):
                await self.send(type="choice_rejected", turn=m.get("turn"))
                return None
            self.pending_choice = None  # consume before any await: no duplicate submissions
            self.utt = None
            await self._resume_probe()
            await self.barge()
            self.turn += 1
            self.spawn(self._process(self.turn, b"", True, recognized=m["text"]))
        elif kind == "utterance_start":
            if self.muted:
                return None
            self.utt, self.utt_id = bytearray(), m.get("utt_id")
            if self.prepare:
                self.sess.discard()
                self.stable = Stable()
            self.preview_after = self.preview_step
            self.utt_interrupted = bool(m.get("interrupted"))
        elif kind == "utterance_end":
            if self.utt is None or m.get("utt_id") != self.utt_id:
                return None
            pcm, self.utt = bytes(self.utt), None
            if len(pcm) < 16000 * 2 * 0.25:  # under 250 ms: noise, not speech
                await self._resume_probe()
                return None
            if hasattr(self.ws,'received'):
                self.ws.received=self.utt_id if isinstance(self.utt_id,str) and len(self.utt_id)<=80 else None
            if self.probe and self.probe["id"] == self.utt_id:
                self.probe_task = self.spawn(self._recognize_probe(self.probe, pcm))
                return None
            if self.busy and not self.draining:
                await self.barge()  # a new utterance always supersedes a running turn
            self.turn += 1
            self.spawn(self._process(self.turn, pcm, self.utt_interrupted, uid=self.utt_id,owner=self.stable))
        elif kind == "barge_in":
            await self.barge()
        elif kind == "approval":
            await self._on_approval(m)
        elif kind == "end":
            return "end"
        return None

    def _on_audio(self, data: bytes) -> None:
        if self.utt is None or self.muted:
            return
        if len(self.utt) + len(data) > self.cfg.max_utterance_bytes:
            if self.prepare: self.sess.discard()
            self.utt = None  # over the cap: drop the utterance rather than buffer without bound
            self.spawn(self.send(type="error", message="utterance too long"))
            self.spawn(self._resume_probe())
            return
        self.utt += data
        if self.prepare and self.sess.draft and (len(self.utt)>WINDOW or not quiet(self.utt)):
            self.sess.discard()  # any resumption invalidates a speculative request immediately
        if self.preview and len(self.utt) >= self.preview_after and (self.preview_task is None or self.preview_task.done()):
            self.preview_after = len(self.utt) + self.preview_step
            self.preview_task = self.spawn(self._preview(self.utt, self.utt_id, bytes(self.utt[-WINDOW:])))

    async def _preview(self, utterance, uid, pcm):
        # Display by default; provisional work requires the isolated opt-in text worker.
        if self.utt is not utterance or self.muted or self.closing:
            return
        try:
            text = (await self.preview.transcribe(pcm)).strip()[:self.cfg.max_text_chars]
            if self.utt is utterance and not self.muted and not self.closing and self.meaningful(text):
                if (self.prepare and not self.probe and not self.utt_interrupted and not self.busy
                        and not self.draining and self.auth_ok() and not self.ws.closed):
                    if self.sess.draft and self.sess.draft.key != signature(text):
                        self.sess.discard()
                    if self.stable.offer(text,len(utterance),paused=quiet(utterance)):
                        self.sess.prepare(text,owner=self.stable)
                await self.send(type="transcript_draft", utt_id=uid, text=text)
        except Exception:
            pass  # final recognition still runs; drafts are best-effort

    async def _on_approval(self, m: dict) -> None:
        rid, choice = m.get("request_id"), m.get("choice")
        allowed = self.pending_approvals.get(rid)
        if allowed is None or choice not in CHOICES or choice not in allowed:
            await self.send(type="error", message="unknown or invalid approval response")
            return
        try:
            await self.sess.approve(rid, choice)
        except BackendError as exc:
            log.warning("approval failed: %s", exc)
            await self.send(type="error", message="Could not send that approval response.")
            return
        if self.pending_approvals.pop(rid, None) is None: return
        if self.busy and not self.draining: await self.activity("thinking")
        await self.send(type="approval_resolved", request_id=rid, choice=choice)

    # VAD only pauses the browser. Keep generation/audio recoverable until STT confirms words.
    async def _start_probe(self, m):
        pid = m.get("probe_id")
        if self.muted or not isinstance(pid, str) or len(pid) > 80:
            return
        for task in (self.probe_task, self.probe_watch):
            if task:
                task.cancel()
        heard = m.get("heard") if isinstance(m.get("heard"), dict) else {}
        self.probe = {"id": pid, "heard": {k: str(heard.get(k, ""))[:4000] for k in ("completed", "partial")}}
        probe = self.probe
        async def expire():
            await asyncio.sleep(75)
            if self.probe is probe:
                self.utt = None
                await self._resume_probe()
        self.probe_watch = self.spawn(expire())

    async def _resume_probe(self):
        probe, self.probe = self.probe, None
        for task in (self.probe_task, self.probe_watch):
            if task and task is not asyncio.current_task():
                task.cancel()
        if probe:
            await self.send(type="speech_resume", probe_id=probe["id"], busy=self.busy)
            if self.pending_choice is not None:
                await self.send(type="conversation_choices", turn=self.pending_choice, choices=["Yes", "No"])

    @staticmethod
    def meaningful(text):
        # Only explicit non-speech annotations/fillers are ignored: short 'no'/'stop' are meaningful.
        words = re.sub(r"[^\w\s]", "", text.lower()).strip()
        return bool(words) and words not in {"cough", "coughing", "noise", "silence", "inaudible", "unintelligible",
                                              "background noise", "breathing", "sigh", "sighing", "uh", "um", "hmm"}

    async def _recognize_probe(self, probe, pcm):
        try:
            text = (await asyncio.wait_for(self.sess.transcribe(pcm), 20)).strip()[:self.cfg.max_text_chars]
        except Exception:
            if self.probe is probe:
                await self.send(type="notice", message="Could not hear clear words; resuming the answer.")
                await self._resume_probe()
            return
        if self.probe is not probe or self.closing:
            return
        if not self.meaningful(text):
            await self._resume_probe()
            return
        self.probe = None
        if self.probe_watch:
            self.probe_watch.cancel()
        await self.barge(probe_id=probe["id"])
        self.turn += 1
        heard = probe["heard"]
        context = ("[Voice interruption: adapt to the user's new words; do not blindly resume the old answer. "
                   "Playback evidence is approximate, not proof of attention. Completed audible sentences: "
                   + repr(heard["completed"]) + ". Sentence cut part-way (NOT fully heard): "
                   + repr(heard["partial"]) + ". Remaining generated text was not confirmed heard.]\n")
        # Stop-only requests cancel without generating another spoken answer.
        if re.sub(r"[^\w\s]", "", text.lower()).strip() in {"stop", "stop please", "please stop", "stop talking", "be quiet"}:
            self.interrupted_next = False
            await self.send(type="transcript", role="user", text=text, turn=self.turn, utt_id=probe["id"])
            await self.send(type="state", state="listening", turn=self.turn)
            return
        await self._process(self.turn, b"", True, recognized=text, context=context, uid=probe["id"])

    # -- barge-in -----------------------------------------------------------------------------
    async def barge(self, probe_id=None) -> None:
        """The user spoke over the agent: silence audio now, supersede the turn, ask the backend to stop."""
        if self.prepare: self.sess.discard()
        self.turn += 1
        await self._clear_approvals()
        self.pending_choice = None
        await self.send(type="conversation_choices", turn=self.turn, choices=[])
        self.chunker = SentenceChunker()
        while not self.tts_q.empty():
            self.tts_q.get_nowait()
        self._cancel_synth()
        self.interrupted_next = True
        if self.busy and not self.draining:
            self.draining = True
            self.drained.clear()
            try:  # supported, safe cancellation; completed tool side effects are NOT undone
                await self.sess.interrupt()
            except Exception as exc:
                log.warning("interrupt failed: %s", exc)
                self.draining = False
                self.drained.set()
        await self.send(type="barged", turn=self.turn, probe_id=probe_id)

    async def _clear_approvals(self):
        pending, self.pending_approvals = self.pending_approvals, {}
        for rid in pending:
            await self.send(type='approval_resolved', request_id=rid)

    async def activity(self,code):
        if hasattr(self.ws,'event_id') and code in (
            'transcribing','thinking','weather','search','calculate','exchange','read','edit','command',
            'web','files','guide','history','process','verify','device','working','lookup_failed','preparing','approval','queued'):
            await self.send(type='activity',code=code,turn=self.turn)

    # -- a turn -------------------------------------------------------------------------------
    async def _process(self, turn: int, pcm: bytes, interrupted: bool, recognized=None, context="", uid=None, owner=None) -> None:
        await self.send(type="state", state="thinking", turn=turn)
        if turn != self.turn: return
        if recognized is None: await self.activity('transcribing')
        stt_started = time.monotonic()
        try:
            text = recognized if recognized is not None else (await self.sess.transcribe(pcm)).strip()
        except Exception as exc:
            if turn == self.turn:
                if self.prepare: self.sess.discard()
                log.warning("stt failed: %s", exc)
                await self.send(type="error", message="Could not transcribe audio.", turn=turn)
                await self.send(type="state", state="listening", turn=turn)
            return
        if turn != self.turn:
            return  # superseded while transcribing
        log.info("latency stt_ms=%d", (time.monotonic() - stt_started) * 1000)
        text = text[: self.cfg.max_text_chars]
        if not text:
            if self.prepare: self.sess.discard()
            await self.send(type="transcript_draft", utt_id=uid, text="", final=True)
            await self.send(type="state", state="listening", turn=turn)
            return
        await self.send(type="transcript", role="user", text=text, turn=turn, utt_id=uid)
        self.pending_choice = None
        await self.send(type="conversation_choices", turn=turn, choices=[])
        if self.draining:
            try:
                await asyncio.wait_for(self.drained.wait(), self.cfg.drain_timeout)
            except asyncio.TimeoutError:
                # Fail closed: the interrupted turn has not confirmed it stopped, so a late delta could be
                # mistaken for the new reply. Do not submit; ask the user to retry.
                await self.send(type="error", message="The previous answer is still stopping. Please say that again in a moment.", turn=turn)
                await self.send(type="state", state="listening", turn=turn)
                return
        if turn != self.turn:
            return
        flag = interrupted or self.interrupted_next
        self.interrupted_next = False
        await self.activity("thinking")
        if turn != self.turn or self.closing or self.ws.closed or not self.auth_ok():return
        self.busy = True
        self.active_turn = turn
        self.submit_t, self.first_delta_logged = time.monotonic(), False
        self.first_sentence_logged = self.first_audio_logged = False
        try:
            # utterance_end committed the audio before recognition started. Mute
            # drops partial capture and speculative drafts, not the final question.
            if self.prepare:
                await self.sess.submit(context + text, interrupted=flag,owner=owner)
            else:
                await self.sess.submit(context + text, interrupted=flag)
        except Exception as exc:
            self.busy = False
            log.warning("submit failed: %s", exc)
            await self.send(type="error", message="Could not send that to Hermes.", turn=turn)
            await self.send(type="state", state="listening", turn=turn)

    # -- gateway events -------------------------------------------------------------------------
    async def _events(self) -> None:
        reply = ""
        while True:
            ev = await self.sess.next_event()
            kind = ev.get("type")
            if kind in ("delta", "complete", "approval") and not (self.busy or self.draining):
                continue  # not a turn this call submitted (e.g. another surface on a shared session)
            if kind == 'start' and self.busy and not self.draining:
                await self.activity('thinking')
            if kind=='activity':
                if self.busy and not self.draining:await self.activity(ev.get('code'))
                continue
            if kind == "delta":
                if self.draining:
                    continue
                if not self.first_delta_logged:
                    self.first_delta_logged = True
                    await self.activity('preparing')
                    if self.draining or not self.busy: continue
                    log.info("latency first_delta_ms=%s", self._since_submit())
                reply += ev.get("text", "")
                for s in self.chunker.feed(ev.get("text", ""),
                                           short_first=self.quick_conversation and not self.first_sentence_logged):
                    self._queue_sentence(s)
            elif kind == "admitted":
                if self.busy and not self.draining and isinstance(ev.get("elapsed_ms"), (int, float)):
                    log.info("latency gateway_admit_ms=%d", ev["elapsed_ms"])
            elif kind == "complete":
                if self.draining:
                    self.draining, self.busy = False, False
                    self.drained.set()
                    reply = ""
                    continue
                turn = self.turn
                if self.quick_conversation and ev.get('timed_out'):
                    self.busy = False
                    self.chunker = SentenceChunker()
                    reply = ''
                    await self.send(type='state', state='listening', turn=turn)
                    if turn == self.turn and not self.closing:
                        await self.send(type='notice', turn=turn,
                                        message='No reply in time. Please try again.')
                    continue
                await self._clear_approvals()
                if turn == self.turn and not self.first_delta_logged: await self.activity('preparing')
                if turn != self.turn:
                    self.draining = self.busy = False
                    self.drained.set()
                    reply = ''
                    continue
                self.busy = False
                final = ev.get("text") or reply
                if not reply and final:  # nothing streamed: speak the whole final text
                    for s in self.chunker.feed(final + "\n"):
                        self._queue_sentence(s)
                for s in self.chunker.flush():
                    self._queue_sentence(s)
                await self.send(type="transcript", role="assistant", text=final, turn=turn)
                if turn != self.turn:
                    reply = ''
                    continue
                if self.yes_no_question(final):
                    self.pending_choice = self.turn
                    await self.send(type="conversation_choices", turn=self.turn, choices=["Yes", "No"])
                self.tts_q.put_nowait((turn, None))
                reply = ""
            elif kind == "approval":
                if self.draining:
                    continue
                rid = ev.get("request_id", "")
                choices = [c for c in ev.get("choices", []) if c in CHOICES] or ["once", "deny"]
                if "deny" not in choices:
                    choices.append("deny")
                self.pending_approvals[rid] = choices
                await self.activity("approval")
                if self.draining or rid not in self.pending_approvals: continue
                await self.send(type="approval", request_id=rid, command=ev.get("command", ""),
                                description=ev.get("description", ""), choices=choices, turn=self.turn)
            elif kind in ("notice", "error"):
                if not self.draining:
                    if kind == "error":
                        log.warning("upstream error: %s", str(ev.get("message", ""))[:300])
                    await self.send(type=kind, message="Hermes reported an error." if kind == "error"
                                    else str(ev.get("message", ""))[:300], turn=self.turn)
                if kind == 'error': await self._clear_approvals()
                if kind == "error" and self.busy and not self.draining:
                    # No completion will flush this turn. Discard its text and any open speech fence.
                    reply = ''
                    self.chunker = SentenceChunker()
                    self.busy = False
                    await self.send(type="state", state="listening", turn=self.turn)
            elif kind == "conflict":
                # Another surface is (or may be) driving this conversation. We cannot prove which output is ours,
                # so fail closed: speak nothing more, interrupt nothing, end the call (documented in the README).
                self.busy = self.draining = False
                self.turn += 1
                await self.send(type="error", message="Another Hermes surface is using this conversation (%s). "
                                "The call was ended so nothing is mixed up." % "ownership could not be proven", turn=self.turn)
                await self.terminate("shared_conversation_conflict")
                return
            elif kind == "closed":
                await self.send(type="closed", reason="backend_closed")
                await self.ws.close()
                return

    @staticmethod
    def yes_no_question(text):
        # Deliberately conservative: direct final offer/confirmation, not mentions, alternatives or quoted examples.
        if not text.strip().endswith("?") or text.count("?") != 1 or any(c in text for c in ('`', '"', '“', '”')):
            return False
        question = re.split(r"[.!\n]", text.strip())[-1].strip()
        if re.search(r"\bor\b", question, re.I):
            return False
        return bool(re.match(r"^(would you like|do you want|should I|shall I|may I|can I|are you ready|does that (?:help|work|sound)|is that (?:okay|ok|correct|right))\b", question, re.I))

    def _queue_sentence(self, text) -> None:
        if not self.first_sentence_logged:
            self.first_sentence_logged = True
            log.info("latency first_sentence_ms=%s", self._since_submit())
        self.tts_q.put_nowait((self.turn, text))

    async def _speaker(self) -> None:
        """Start synthesis for queued sentences with strictly bounded prefetch: at most MAX_SYNTH unfinished-or-
        undelivered audio tasks exist at once (including the one the sender is delivering)."""
        streamed_turn = None
        try:
            while True:
                turn, text = await self.tts_q.get()
                if turn != self.turn:
                    continue
                if text is None:
                    self.send_q.put_nowait((turn, None, None))
                    continue
                await self.synth_slots.acquire()  # released by _free when delivered or dropped
                if turn != self.turn:  # barged while waiting for a slot
                    self.synth_slots.release()
                    continue
                if self.stream_first and streamed_turn != turn:
                    streamed_turn=turn
                    gate=asyncio.Event()
                    task=asyncio.create_task(self._stream(turn,text,gate))
                    task.ordered=gate
                else:
                    task = asyncio.ensure_future(self._synth(text))
                self.synth_tasks.add(task)
                self.held.add(task)
                task.add_done_callback(self._synth_done)
                self.send_q.put_nowait((turn, text, task))
        finally:
            self._drop_send_q()

    async def _stream(self,turn,text,gate):
        await gate.wait()  # sender owns the wire, including the final packet
        t0=time.monotonic()
        async with asyncio.timeout(35), contextlib.aclosing(parts(self.tts, text)) as packets:
            async for audio,final,fmt in packets:
                if turn!=self.turn or self.closing or self.ws.closed or not self.auth_ok(): return
                self.seq+=1
                if not self.first_audio_logged:
                    self.first_audio_logged=True
                    log.info('latency first_packet synth_ms=%d bytes=%d since_submit_ms=%s',
                             (time.monotonic()-t0)*1000,len(audio),self._since_submit())
                await self.send(type='tts',turn=turn,seq=self.seq,format=fmt,text=text,more=not final)
                if self.ws.closed or turn!=self.turn or self.closing: return
                await self.ws.send_bytes(audio)

    async def _synth(self, text):
        t0 = time.monotonic()
        audio = await self.tts.synth(text)
        return audio, time.monotonic() - t0

    def _synth_done(self, task) -> None:
        self.synth_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieve: a dropped task's failure must not become an unretrieved exception

    def _free(self, task) -> None:
        if task in self.held:
            self.held.discard(task)
            self.synth_slots.release()

    def _cancel_synth(self) -> None:
        """Cancel every synthesis this call owns (active and queued) and release their slots."""
        for t in list(self.synth_tasks):
            t.cancel()
        self._drop_send_q()

    def _drop_send_q(self) -> None:
        while not self.send_q.empty():
            t = self.send_q.get_nowait()[2]
            if t:
                t.cancel()
                self._free(t)
        for t in list(self.synth_tasks):
            t.cancel()

    async def _sender(self) -> None:
        while True:
            turn, text, task = await self.send_q.get()
            try:
                await self._deliver(turn, text, task)
            finally:
                if task:
                    task.cancel()
                    self._free(task)

    async def _deliver(self, turn, text, task) -> None:
        if turn != self.turn:
            return
        if text is None:
            await self.send(type="tts_end", turn=turn)
            return
        # wait() never raises the task's own cancellation, so a cancelled SENDER still propagates.
        if hasattr(task,"ordered"): task.ordered.set()
        await asyncio.wait({task})
        if turn != self.turn or task.cancelled():
            return  # barge cancelled this sentence's synthesis
        if task.exception() is not None:
            log.warning("tts failed: %s", task.exception())
            await self.send(type="error", message="Speech failed.", turn=turn)
            return
        if hasattr(task,"ordered"): return
        audio, synth_s = task.result()
        if turn != self.turn:  # barged while synthesizing: never play stale audio
            return
        self.seq += 1
        # Secret-free timing: no transcript text, only sizes and durations.
        if not self.first_audio_logged:  # first audio of the turn only: bounded logging
            self.first_audio_logged = True
            log.info("latency first_audio chars=%d synth_ms=%d bytes=%d since_submit_ms=%s", len(text),
                     synth_s * 1000, len(audio), self._since_submit())
        await self.send(type="tts", turn=turn, seq=self.seq, format="mp3", text=text)
        if not self.ws.closed:
            await self.ws.send_bytes(audio)

    def _since_submit(self):
        return round((time.monotonic() - self.submit_t) * 1000) if self.submit_t else None
