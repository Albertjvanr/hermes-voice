// Call controller: owns the microphone, the socket and playback for exactly one call.
//
// Foreground only. `foregroundLost()` (hidden / pagehide / blur / lock) releases the tracks, recorder,
// audio context and socket and NEVER resumes by itself; the user starts a new call.
// All browser APIs are injected (`env`), so the lifecycle is unit-tested in node without a browser.

import { PreRoll, TurnDetector } from './vad.js'
import { helloFor } from './quick.js'

export const HEARTBEAT_MS = 5000

export class CallController {
  /**
   * env: { getUserMedia(constraints), makeCapture(stream, onFrame) -> {stop()}, openSocket() -> socket,
   *        player: {enqueue(buf, meta), stopAll(), isPlaying(), close()}, now(), setInterval, clearInterval }
   * ui:  { onState(state, info), onTranscript(role, text), onApproval(req), onResolved(id), onError(msg), onEnded(reason) }
   */
  constructor(env, ui, { silenceMs } = {}) {
    this.env = env
    this.ui = ui
    this.detector = new TurnDetector({ silenceMs })
    this.preRoll = new PreRoll()
    this.startGen = 0
    this.ended = true
    this.resetCallState()
  }

  /** Everything that belongs to ONE call. Run at the top of every start(): server turn numbers restart at 0 on
   *  each call, so a stale minTurn / pendingMeta / ttsEnded / uttSeq from a previous (barged) call would drop or
   *  mislabel the next call's fresh audio. startGen/ended are deliberately not touched here. */
  resetCallState() {
    this.ticket = null
    this.recovery = null
    this.lastEvent = this.audioSeq = 0
    this.approvalSent = null
    this.lastSeen = this.lastPing = this.env.now()
    this.awaiting = null
    this.state = 'idle'  // idle | connecting | listening | thinking | speaking | ended
    this.muted = false
    this.backendReady = false // gate: no audio/markers before the server's "ready" (else hello protocol error)
    this.uttId = null
    this.stream = null
    this.capture = null
    this.socket = null
    this.hb = null
    this.uttSeq = 0
    this.capturing = false
    this.barging = false // local barge fired, server's "barged" ack not seen yet
    this.minTurn = 0 // server turns <= minTurn belong to an interrupted turn
    this.pendingMeta = null
    this.thinking = false
    this.ttsEnded = true
    this.interruptedNext = false
    this.probeId = null
    this.choiceTurn = null
    this.choicePending = null
  }

  get active() {
    return !this.ended
  }

  _set(state, info) {
    if (this.state === state && !info) return
    this.state = state
    if (state === 'muted' && this.binding?.mode === 'quick' && !info?.resumed) {
      info = { ...info, quickIdle: !this.thinking && this.ttsEnded && !this.env.player.isPlaying() }
    }
    this.ui.onState(state, info)
  }

  /** Start a call. Safe against being ended/backgrounded while getUserMedia is still pending. */
  async start({ profile, sessionId, csrf, mode }) {
    if (!this.ended) return
    const gen = ++this.startGen
    this.resetCallState()
    this.ended = false
    this.binding = { mode: mode || 'normal', csrf }
    // Synchronous, before any await: this runs inside the Start click, which is the only moment iOS lets the
    // playback and capture AudioContexts be created/resumed.
    try {
      this.env.prepareAudio && this.env.prepareAudio()
    } catch {}
    this._set('connecting')
    let stream
    try {
      stream = await this.env.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
    } catch (err) {
      if (gen === this.startGen) this._finish('mic_denied', err && err.name)
      return
    }
    if (gen !== this.startGen || this.ended) {
      // The call was ended/backgrounded while the permission prompt was open: release immediately.
      stream.getTracks().forEach(t => t.stop())
      return
    }
    this.stream = stream
    this.detector.reset()
    this.preRoll.clear()
    // Any throw from here on must release the microphone/context/socket: _finish does all of it.
    try {
      const socket = this.env.openSocket()
      this.socket = socket
      socket.onopen = () => {
        if (this.socket !== socket) return
        const hello = helloFor({ mode, csrf, profile, sessionId })
        if (this.env.recover) hello.recover = true
        socket.send(JSON.stringify(hello))
      }
      socket.onmessage = ev => this._onMessage(socket, ev.data)
      socket.onclose = () => {
        if (this.socket === socket && !this.ended) this._lost()
      }
      socket.onerror = () => {}
      const capture = this.env.makeCapture(stream, (level, pcm) => {
        if (gen === this.startGen) this._onFrame(level, pcm)
      })
      this.capture = capture
      if (capture && capture.ready && capture.ready.then) {
        capture.ready.then(undefined, err => {
          if (this.capture === capture && !this.ended) this._finish('capture_failed', err && err.message)
        })
      }
      this.hb = this.env.setInterval(() => this._tick(), this.env.recover ? 250 : HEARTBEAT_MS)
    } catch (err) {
      if (gen === this.startGen) this._finish('start_failed', err && err.message)
    }
  }

  _dropSocket() {
    const old = this.socket
    this.socket = null
    if (old) {
      old.onopen = old.onclose = old.onmessage = old.onerror = null
      try { old.close() } catch {}
    }
  }

  _lost(silent = false) {
    if (this.ended || this.recovery) return
    if (!this.ticket) return this._finish('connection_lost')
    const now = this.env.now()
    this.recovery = { until: (silent ? this.lastSeen : now) + 30000, next: now, tries: 0, partial: this.capturing,
                      playing: !this.ttsEnded || this.env.player.isPlaying() }
    this.backendReady = false
    this._dropSocket()
    for (const t of this.stream.getTracks()) t.enabled = false
    this.capturing = this.barging = false
    this.probeId = this.pendingMeta = this.choicePending = null
    this.interruptedNext = false
    this.preRoll.clear(); this.detector.reset(); this._clearChoices()
    this.ui.onResolved?.(); this.ui.onAudio?.(null); this.ui.onDraft?.('', '')
    this.env.player.stopAll()
    this._set('reconnecting')
    this._tick()
  }

  _tick() {
    if (this.ended) return
    const now = this.env.now(), r = this.recovery
    if (this.env.hidden?.()) return this.foregroundLost()
    if (this.stream?.getTracks().some(t => t.readyState === 'ended')) return this._finish('capture_failed')
    if (!r) {
      if (this.ticket && now - this.lastSeen >= 8500) return this._lost(true)
      if (!this.env.recover || now - this.lastPing >= 2500) {
        this.lastPing = now
        this._send({ type: 'ping' })
      }
      return
    }
    if (now >= r.until) return this._finish('resume_timeout')
    const secs = Math.ceil((r.until - now) / 1000)
    if (secs !== r.secs) { r.secs = secs; this.ui.onCountdown?.(secs) }
    if (this.socket && now >= r.cutoff) this._dropSocket()
    if (this.socket || now < r.next) return
    r.next = now + Math.min(3000, 450 * 2 ** r.tries++) + Math.random() * 200
    r.cutoff = now + 4000
    try {
      const s = this.socket = this.env.openSocket()
      s.onopen = () => {
        if (this.socket !== s || this.recovery !== r || this.ended) return
        if (this.env.now() >= r.until) return this._finish('resume_timeout')
        try {
          s.send(JSON.stringify({ type:'hello', ...this.binding, resume:this.ticket,
            after:this.lastEvent, audio_seq:this.audioSeq, playing:r.playing }))
        } catch { this._dropSocket() }
      }
      s.onmessage = ev => this._onMessage(s, ev.data)
      s.onclose = () => {
        if (this.socket !== s || this.ended) return
        if (this.recovery) this._dropSocket()
        else this._lost()
      }
      s.onerror = () => {}
    } catch { this._dropSocket() }
  }

  _resume(m) {
    const r = this.recovery
    if (!r || !m.resume || this.ended) return
    if (this.env.now() >= r.until) return this._finish('resume_timeout')
    if (this.env.hidden?.()) return this.foregroundLost()
    this.ticket = m.resume
    if (Number.isSafeInteger(m.audio_seq)) this.audioSeq = m.audio_seq
    this.recovery = null
    this.thinking = !!m.busy
    this.ttsEnded = true
    this.lastSeen = this.env.now()
    this._send({ type:'resume_ack' })
    if (this.recovery) return
    this._send({ type:'mute', muted:this.muted })
    if (this.recovery) return
    for (const t of this.stream.getTracks()) {
      if (t.readyState === 'ended') return this._finish('capture_failed')
      t.enabled = !this.muted
    }
    this.backendReady = true
    this._set(this._phase(), { resumed:true })
    for (const ev of m.events || []) {
      if (ev.event_id <= this.lastEvent) continue
      if (ev.type === 'transcript' && !this._stale(ev.turn)) this.ui.onTranscript(ev.role,ev.text)
      if (ev.type === 'activity' && ev.turn === m.turn && !this._stale(ev.turn)) this.ui.onActivity?.(ev.code,ev.turn,true)
      if (ev.type === 'barged') this.minTurn = Math.max(this.minTurn,ev.turn)
      if (ev.type === 'error') this.ui.onError('The previous turn reported an error. Check before repeating it.')
    }
    this.lastEvent = m.event_id
    if (m.choice != null && !this._stale(m.choice)) {
      this.choiceTurn = m.choice
      this.ui.onChoices?.(['Yes','No'])
    }
    if (m.approval) this.ui.onApproval(m.approval)
    this.ui.onRecovered?.(m)
    this.env.player.resume?.()
    this.capture?.resume?.()
    const uncertain = this.approvalSent && m.approval?.request_id !== this.approvalSent
    this.approvalSent = null
    if (uncertain || m.truncated || (this.awaiting && m.received !== this.awaiting)) {
      this.ui.onError('Request status unconfirmed. Check the conversation before repeating anything.')
    } else if (r.partial || m.partial) {
      this.ui.onError('The last phrase was cut off. Please repeat just that part.')
    } else if (m.missed_audio || r.playing) this.ui.onError('Audio was interrupted. Check the transcript for the reply.')
    this.awaiting = null
  }

  _send(obj) {
    const s = this.socket
    if (this.recovery) return
    try { if (s && s.readyState === 1) s.send(JSON.stringify(obj)) } catch { this._lost() }
  }

  _sendBinary(buf) {
    const s = this.socket
    if (this.recovery) return
    try { if (s && s.readyState === 1) s.send(buf) } catch { this._lost() }
  }

  setMuted(muted) {
    if (this.recovery) return
    this.muted = !!muted
    if (this.ticket) for (const t of this.stream.getTracks()) t.enabled = !this.muted
    if (this.muted) this.ui.onAudio?.(null)
    if (this.muted) {
      this.ui.onDraft?.('', '')
      this.capturing = false
      this.detector.endTurn()
      this.preRoll.clear()
    }
    this._send({ type: 'mute', muted: this.muted })
    if (!this.ended && !this.recovery) this._set(this._phase())
  }

  _phase() {
    // Quick mute affects the microphone, not an answer in progress.
    if (this.muted && this.binding?.mode !== 'quick') return 'muted'
    if (this.capturing) return 'listening'
    // Queued/decoding audio still counts for interruption, but is not speech yet.
    if (this.env.player.isPlaying()) return this.env.player.hasSource?.() === false ? 'thinking' : 'speaking'
    if (this.thinking || (this.muted && !this.ttsEnded)) return 'thinking'
    return this.muted ? 'muted' : 'listening'
  }

  // ---- microphone frames ----------------------------------------------------------------------
  _onFrame(level, pcm) {
    if (this.ended || this.muted || !this.backendReady) return // nothing is sent or buffered before "ready"
    const now = this.env.now()
    this.ui.onAudio?.({ level, pcm, now })
    this.preRoll.push(pcm, now)
    const agentActive = this.thinking || this.env.player.isPlaying()
    const ev = this.detector.update(level, now, agentActive)
    if (this.capturing && !ev) {
      this._sendBinary(pcm)
      this.preRoll.clear() // already delivered; pre-roll only serves the NEXT onset
      return
    }
    if (!ev) return
    if (ev.type === 'speech_start') {
      this._clearChoices()
      this.ui.onDraft?.('', 'Listening…')
      this.capturing = true
      const id = 'u' + ++this.uttSeq
      if (ev.duringActive || this.probeId) this._bargeIn(id)
      this.uttId = id
      this._send({ type: 'utterance_start', utt_id: id, interrupted: this.interruptedNext })
      if (this.recovery || this.ended) return
      this.interruptedNext = false
      // Pre-roll first: the words that tripped the trigger must not be lost.
      for (const chunk of this.preRoll.drain()) this._sendBinary(chunk)
      this.thinking = false
      this._set('listening')
    } else if (ev.type === 'speech_end' && this.capturing) {
      this.capturing = false
      this.ui.onDraft?.(null, 'Transcribing…')
      this.awaiting = this.uttId
      this._send({ type: 'utterance_end', utt_id: this.uttId })
      if (this.recovery || this.ended) return
      this.thinking = true
      this._set('thinking')
      this.ui.onActivity?.('transcribing')
    }
  }

  /** VAD is only a candidate: pause reversibly until transcription confirms speech. */
  _bargeIn(id) {
    this.env.player.pause()
    this.probeId = id
    this.interruptedNext = true
    this._send({ type: 'speech_probe', probe_id: id, heard: this.env.player.heard?.() })
  }

  // ---- server messages ------------------------------------------------------------------------
  _onMessage(socket, data) {
    if (this.socket !== socket || this.ended) return // a closed/replaced call can never act
    this.lastSeen = this.env.now()
    if (typeof data !== 'string') {
      if (this.recovery) return
      const meta = this.pendingMeta
      this.pendingMeta = null
      if (meta && !this._stale(meta.turn)) {
        this.audioSeq = meta.seq
        this.ttsEnded = false
        this.env.player.enqueue(data, meta)
        if (!this.probeId) this._set(this._phase())
      }
      return
    }
    let m
    try {
      m = JSON.parse(data)
    } catch {
      return
    }
    if (this.recovery) {
      if (m.type === 'resumed') this._resume(m)
      else if (m.type === 'closed' || m.type === 'error') this._finish(m.reason || 'resume_failed')
      return
    }
    if (m.event_id && m.event_id <= this.lastEvent) return
    if (m.event_id) this.lastEvent = m.event_id
    switch (m.type) {
      case 'activity':
        if (!this.probeId && !this.capturing && !this._stale(m.turn)) this.ui.onActivity?.(m.code,m.turn)
        break
      case 'ready':
        if (this.env.recover && m.resume) this.ticket = m.resume
        this.backendReady = true
        this._set('listening', { sessionId: m.session_id })
        break
      case 'barged':
        if (this.binding?.mode === 'quick') this.ttsEnded = true
        this.env.player.stopAll()
        this.choicePending = null
        if (this.probeId && m.probe_id && this.probeId !== m.probe_id) this.env.player.pause()
        else this.probeId = null
        this.barging = false
        this.minTurn = m.turn
        break
      case 'speech_resume':
        if (m.probe_id === this.probeId) {
          this.ui.onDraft?.('', '')
          this.probeId = null
          this.env.player.resume()
          this.thinking = !!m.busy
          this._set(this._phase())
        }
        break
      case 'state':
        if (m.state === 'thinking' && !this._stale(m.turn)) {
          this.thinking = true
          this._set('thinking')
        } else if (m.state === 'listening' && !this._stale(m.turn)) {
          this.thinking = false
          this._set(this._phase())
        }
        break
      case 'transcript':
        if (m.role === 'user' && m.utt_id === this.awaiting) this.awaiting = null
        if (m.role === 'user' && !this.capturing && (!m.utt_id || m.utt_id === this.uttId)) this.ui.onDraft?.('', '')
        if (m.role === 'user' || !this._stale(m.turn)) this.ui.onTranscript(m.role, m.text)
        break
      case 'transcript_draft':
        if (m.final && m.utt_id === this.uttId) this.ui.onDraft?.('', '')
        else if (this.capturing && !this.muted && m.utt_id === this.uttId) this.ui.onDraft?.(m.text, 'Live draft · English')
        break
      case 'choice_rejected':
        if (this.choicePending === m.turn) {
          this.choicePending = null
          if (!this.probeId) this.env.player.resume()
        }
        break
      case 'conversation_choices':
        if (!m.choices?.length) this._clearChoices()
        else if (!this._stale(m.turn) && !this.capturing && !this.probeId) {
          this.choiceTurn = m.turn
          this.ui.onChoices?.(['Yes', 'No'])
        }
        break
      case 'tts':
        this.pendingMeta = this._stale(m.turn) ? null : m
        this.thinking = false
        break
      case 'tts_end':
        if (!this._stale(m.turn)) {
          this.ttsEnded = true
          this.thinking = false
          this._set(this._phase())
        }
        break
      case 'approval':
        this.ui.onApproval(m)
        break
      case 'approval_resolved':
        if (this.approvalSent === m.request_id) this.approvalSent = null
        this.ui.onResolved(m.request_id)
        break
      case 'error':
        this.approvalSent = null
        this.ui.onDraft?.('', '')
        this.ui.onError(m.message)
        if (this.thinking && m.turn !== undefined) this.thinking = false
        break
      case 'notice':
        this.ui.onError(m.message)
        break
      case 'closed':
        this._finish(m.reason || 'closed')
        break
    }
  }

  _stale(turn) {
    return this.barging || (typeof turn === 'number' && turn <= this.minTurn)
  }

  playbackStarted() {
    if (!this.ended && !this.recovery && !this.probeId) this._set(this._phase())
  }

  /** Called by the player when its queue drains. */
  playbackIdle() {
    if (this.ended) return
    if (!this.recovery && this.ttsEnded) this._set(this._phase())
    else if (!this.recovery && this.state === 'speaking') this._set('thinking')
  }

  respondApproval(requestId, choice) {
    if (this.recovery || this.ended || this.approvalSent === requestId) return
    this.approvalSent = requestId
    this._send({ type: 'approval', request_id: requestId, choice })
  }

  _clearChoices() {
    this.choiceTurn = null
    this.ui.onChoices?.([])
  }

  choose(text) {
    if (this.ended || !this.backendReady || this.choiceTurn === null || !['Yes', 'No'].includes(text)) return
    const turn = this.choiceTurn
    this._clearChoices()
    this.choicePending = turn
    this.env.player.pause()
    this._send({ type: 'conversation_choice', turn, text })
  }

  // ---- lifecycle ------------------------------------------------------------------------------
  /** User pressed End call: tell the server to detach (the conversation is kept), then release. */
  end() {
    if (this.ended) return
    this._send({ type: 'end' })
    this._finish('ended')
  }

  /** The page was hidden / blurred / locked: release everything, never auto-resume. */
  foregroundLost() {
    if (this.ended) return
    this._send({ type:'end' })
    this._finish('background')
  }

  _finish(reason, detail) {
    this.startGen++ // invalidates a pending getUserMedia
    if (this.ticket && (this.recovery || ['capture_failed','background','ended'].includes(reason))) {
      try { this.env.abandon?.({ ...this.binding, resume:this.ticket }) } catch {}
    }
    this.recovery = null
    this.ticket = null
    const wasEnded = this.ended
    this.ended = true
    this._clearChoices()
    this.ui.onDraft?.('', '')
    this.ui.onAudio?.(null)
    if (this.hb !== null) this.env.clearInterval(this.hb)
    this.hb = null
    try {
      this.capture && this.capture.stop()
    } catch {}
    this.capture = null
    if (this.stream) this.stream.getTracks().forEach(t => t.stop())
    this.stream = null
    try {
      this.env.releaseAudio && this.env.releaseAudio() // a context prepared in the gesture but never used
    } catch {}
    this.backendReady = false
    try {
      this.env.player.stopAll()
      this.env.player.close && this.env.player.close()
    } catch {}
    const s = this.socket
    this.socket = null
    if (s) {
      s.onmessage = s.onclose = s.onopen = null
      try {
        s.close()
      } catch {}
    }
    this.capturing = false
    this.thinking = false
    this.barging = false
    this.pendingMeta = null
    this.detector.reset()
    this.preRoll.clear()
    this.muted = false
    this.state = 'ended'
    if (!wasEnded || reason) this.ui.onEnded(reason, detail)
  }
}
