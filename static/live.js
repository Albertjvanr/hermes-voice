// GPT-Live trial (QUICK ONLY) browser side. DOM-free: every browser API is injected so the lifecycle is unit-tested in node.
//
// Order matters and is the whole point: the socket opens FIRST and the microphone is requested ONLY after the server
// reports `ready` (its provider session really started). Provider/credit/quota/unavailable failures therefore never
// reach the microphone prompt. The browser sends only mic audio, mute, ping, end and approval answers: it never sends
// provider events, config, tool results or delegation ids. Nothing here ever falls back to another engine.

import { makeAnalyserTap } from './analyser.js'
import { TurnDetector } from './vad.js'

export const LIVE_LABEL = 'Live trial · GPT-Live'
export const LIVE_RATE = 16000
export const HEARTBEAT_MS = 5000
export const MAX_QUEUED_S = 2 // STRICT total queued playback (already scheduled + the incoming chunk's own duration): low latency, bounded memory
export const RESYNC_LEAD_S = 0.03 // after an underrun, schedule just ahead of the clock instead of in the past
export const BARGE_SUSTAIN_MS = 450 // speech must persist this long over playing audio: coughs and backchannels do not flush
export const BARGE_SILENCE_MS = 500 // quiet needed after a flush before new provider audio is trusted again
export const BARGE_GATE_MAX_MS = 3000 // late audio of the cut-off reply is dropped for at most this long
export const ENGINE_LABELS = {
  normal: 'Engine: chained (Hermes agent)',
  quick: 'Engine: chained (Quick · Hermes)',
  live: 'Engine: GPT-Live trial (Quick)',
}

export function engineLabel(mode) {
  return ENGINE_LABELS[mode] || ENGINE_LABELS.normal
}

export const LIVE_ENDED_COPY = {
  live_unavailable: 'Live is unavailable, so nothing was started. Quick Call (the standard engine) is unchanged.',
  live_cleared: 'Live was cleared. The next Live call starts fresh.',
  duration_limit: 'Live reached its time limit for one call.',
  playback_overflow: 'Live stopped because the reply audio arrived faster than it could be played, and a partial reply is worse than none. Nothing was done on the backend by this; start Live again.',
  provider_closed: 'The Live provider ended the session.',
  heartbeat_timeout: 'Live ended: the connection went quiet.',
  server_shutdown: 'Live ended because the server is restarting.',
}

/** Text for the Live availability line. `status` is the server's /api/live answer; null = not loaded. */
export function liveStatusText(status) {
  if (!status) return 'Live trial status unavailable.'
  if (status.available) return status.message || 'Live trial is available.'
  return [status.message, status.detail].filter(Boolean).join(' ')
}

/** The Live button is offered only when the server says it is available (it still fails closed on its own). */
export function liveButtonState(status, activeMode, clearing) {
  if (activeMode === 'live') return { disabled: false, text: 'End Live trial' }
  return { disabled: !(status && status.available) || activeMode !== null || !!clearing, text: 'Live trial' }
}

/** PCM16 chunks -> scheduled Web Audio. Context creation is injected. `flush` drops everything not yet played (barge-in);
 *  `stopAll` is the same for teardown. `readVisualization` is the REAL amplitude of what is being played, whatever the mic does. */
export function makePcmPlayer({ createContext, onIdle, rate = LIVE_RATE }) {
  let ctx = null
  let tap = null
  let closed = false
  let next = 0
  let active = new Set()
  let epoch = 0
  let overflowed = false // latched: after an overflow nothing more is scheduled (the owner ends the call)

  function ensure() {
    if (closed) return null
    if (!ctx) {
      ctx = createContext()
      tap = makeAnalyserTap(ctx)
    }
    return ctx
  }

  function flush() {
    epoch++
    next = 0
    const n = active.size
    for (const s of active) {
      s.onended = null
      try {
        s.stop()
        s.disconnect?.()
      } catch {}
    }
    active = new Set()
    return n
  }

  return {
    prime() {
      const c = ensure()
      try {
        const p = c && c.resume && c.resume()
        if (p && p.catch) p.catch(() => {})
      } catch {}
    },
    /** -> 'ok' | 'ignored' | 'overflow'. Never silently drops part of a reply: when the chunk would push the TOTAL queue
     *  (including its own duration) past MAX_QUEUED_S nothing of it is scheduled, the queue is flushed, the player latches
     *  and the caller is told, so it can end the call explicitly instead of leaving half a reply. */
    enqueue(buf) {
      const c = ensure()
      if (!c || !buf || buf.byteLength < 2 || overflowed) return 'ignored'
      const view = new Int16Array(buf.slice(0, buf.byteLength - (buf.byteLength % 2)))
      const now = c.currentTime || 0
      const start = next < now ? now + RESYNC_LEAD_S : next
      if (start + view.length / rate - now > MAX_QUEUED_S) {
        overflowed = true
        flush()
        return 'overflow'
      }
      const audio = c.createBuffer(1, view.length, rate)
      const ch = audio.getChannelData(0)
      for (let i = 0; i < view.length; i++) ch[i] = view[i] / 32768
      const src = c.createBufferSource()
      src.buffer = audio
      src.connect(c.destination)
      tap?.connect(src) // read-only side branch: never a second audible route
      const mine = epoch
      src.onended = () => {
        if (mine !== epoch) return // flushed audio can never act
        active.delete(src)
        src.disconnect?.()
        if (!active.size && !closed) onIdle && onIdle()
      }
      active.add(src)
      next = start + audio.duration
      src.start(start)
      return 'ok'
    },
    flush,
    stopAll: flush,
    isPlaying: () => active.size > 0,
    queuedSeconds: () => (ctx ? Math.max(0, next - (ctx.currentTime || 0)) : 0),
    readVisualization() {
      if (closed || !ctx || !tap || active.size === 0 || ctx.state === 'suspended' || next <= (ctx.currentTime || 0)) return null
      return tap.read()
    },
    close() {
      closed = true
      flush()
      tap?.dispose()
      tap = null
      try {
        const p = ctx && ctx.close && ctx.close()
        if (p && p.catch) p.catch(() => {})
      } catch {}
      ctx = null
    },
  }
}

export class LiveController {
  /**
   * env: { getUserMedia, makeCapture(stream,onFrame)->{stop,ready?}, openSocket(), player:{enqueue,stopAll,isPlaying,close},
   *        prepareAudio?, releaseAudio?, setInterval, clearInterval }
   * ui:  { onState(state, info), onLiveTranscript(role, delta, segment), onApproval, onResolved, onError, onEnded(reason, detail, code), onAudio? }
   */
  constructor(env, ui) {
    this.env = env
    this.ui = ui
    this.startGen = 0
    this.ended = true
    this.detector = new TurnDetector({ silenceMs: BARGE_SILENCE_MS, sustainActiveMs: BARGE_SUSTAIN_MS })
    this.reset()
  }

  _now() {
    return this.env.now ? this.env.now() : Date.now()
  }

  reset() {
    this.state = 'idle' // idle | connecting | listening | speaking | muted | ended
    this.muted = false
    this.ready = false
    this.stream = null
    this.capture = null
    this.socket = null
    this.hb = null
    this.micRequested = false
    this.detector.reset()
    this.gated = false // true after a barge-in flush: late audio of the cut-off reply is dropped until the user settles
    this.gateUntil = 0
  }

  get active() {
    return !this.ended
  }

  _set(state, info) {
    if (this.state === state && !info) return
    this.state = state
    this.ui.onState(state, info)
  }

  /** Must be called inside the Start click (audio priming). Opens the socket only; the microphone waits for `ready`. */
  start({ csrf }) {
    if (!this.ended) return
    const gen = ++this.startGen
    this.reset()
    this.ended = false
    try {
      this.env.prepareAudio && this.env.prepareAudio()
    } catch {}
    this._set('connecting')
    try {
      const socket = this.env.openSocket()
      this.socket = socket
      socket.onopen = () => {
        if (this.socket === socket && gen === this.startGen) socket.send(JSON.stringify({ type: 'hello', csrf, mode: 'live' }))
      }
      socket.onmessage = ev => this._onMessage(socket, gen, ev.data)
      socket.onclose = () => {
        if (this.socket === socket && !this.ended) this._finish('connection_lost')
      }
      socket.onerror = () => {}
    } catch (err) {
      this._finish('start_failed', err && err.message)
    }
  }

  async _openMic(gen) {
    this.micRequested = true
    let stream
    try {
      stream = await this.env.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
    } catch (err) {
      if (gen === this.startGen && !this.ended) this._finish('mic_denied', err && err.name)
      return
    }
    if (gen !== this.startGen || this.ended) {
      stream.getTracks().forEach(t => t.stop()) // late permission grant: discard
      return
    }
    this.stream = stream
    try {
      const capture = this.env.makeCapture(stream, (level, pcm) => {
        if (gen === this.startGen) this._onFrame(level, pcm)
      })
      this.capture = capture
      if (capture && capture.ready && capture.ready.then) {
        capture.ready.then(undefined, err => {
          if (this.capture === capture && !this.ended) this._finish('capture_failed', err && err.message)
        })
      }
      this.hb = this.env.setInterval(() => this._send({ type: 'ping' }), HEARTBEAT_MS)
      this._set('listening')
    } catch (err) {
      if (gen === this.startGen) this._finish('start_failed', err && err.message)
    }
  }

  _send(obj) {
    const s = this.socket
    if (s && s.readyState === 1) s.send(JSON.stringify(obj))
  }

  _onFrame(level, pcm) {
    if (this.ended || this.muted || !this.ready) return
    this.ui.onAudio?.({ level, pcm })
    // Barge-in is VAD driven from THIS microphone stream (no second capture): sustained speech over playing audio only.
    const now = this._now()
    const ev = this.detector.update(level, now, this.env.player.isPlaying())
    if (ev && ev.type === 'speech_start' && ev.duringActive) this._bargeIn(now)
    else if (ev && ev.type === 'speech_end') this.gated = false // silence settled: new provider audio is trusted again
    const s = this.socket
    if (s && s.readyState === 1) s.send(pcm)
  }

  /** The user kept talking over the voice: drop what is queued, ignore the cut-off reply's late chunks, tell the server (it
   *  only informs the voice model). This stops PLAYBACK; it never cancels backend work. */
  _bargeIn(now) {
    const p = this.env.player
    if (p.flush) p.flush()
    else p.stopAll()
    this.gated = true
    this.gateUntil = now + BARGE_GATE_MAX_MS
    this._send({ type: 'barge_in' })
    this.ui.onInterrupted?.()
    if (!this.muted) this._set('listening')
  }

  setMuted(muted) {
    this.muted = !!muted
    if (this.muted) this.ui.onAudio?.(null)
    this._send({ type: 'mute', muted: this.muted })
    if (!this.ended && this.ready) this._set(this.muted ? 'muted' : this.env.player.isPlaying() ? 'speaking' : 'listening')
  }

  _onMessage(socket, gen, data) {
    if (this.socket !== socket || gen !== this.startGen || this.ended) return // a closed/replaced call can never act
    if (typeof data !== 'string') {
      if (this.gated && this._now() < this.gateUntil) return // late audio of a reply the user just cut off
      this.gated = false
      if (this.ready && !this.muted) this._set('speaking')
      if (this.ready && this.env.player.enqueue(data) === 'overflow') this._playbackOverflow()
      return
    }
    let m
    try {
      m = JSON.parse(data)
    } catch {
      return
    }
    switch (m.type) {
      case 'ready':
        if (this.ready) return
        this.ready = true
        this._openMic(gen) // the ONLY place the microphone is requested
        break
      case 'live_transcript':
        if ((m.role === 'user' || m.role === 'assistant') && typeof m.delta === 'string') this.ui.onLiveTranscript(m.role, m.delta, m.segment)
        break
      case 'approval':
        this.ui.onApproval(m)
        break
      case 'approval_resolved':
        this.ui.onResolved(m.request_id)
        break
      case 'error':
      case 'notice':
        this.ui.onError(m.message, m.code)
        this.lastCode = m.code || this.lastCode
        break
      case 'closed':
        this._finish(m.reason || 'closed', undefined, m.code || this.lastCode)
        break
    }
  }

  /** Reply audio arrived faster than the strict queue bound allows: stop explicitly (one `end`, one socket teardown). */
  _playbackOverflow() {
    if (this.ended) return
    this._send({ type: 'end' })
    this._finish('playback_overflow')
  }

  /** The player drained: back to listening (never overrides mute). */
  playbackIdle() {
    if (!this.ended && this.ready && !this.muted) this._set('listening')
  }

  respondApproval(requestId, choice) {
    this._send({ type: 'approval', request_id: requestId, choice })
  }

  end() {
    if (this.ended) return
    this._send({ type: 'end' })
    this._finish('ended')
  }

  foregroundLost() {
    if (this.ended) return
    this._send({ type: 'end' }) // best effort; the server also closes the provider on its own heartbeat timeout
    this._finish('background')
  }

  _finish(reason, detail, code) {
    this.startGen++ // invalidates a pending getUserMedia / late setup responses
    const wasEnded = this.ended
    this.ended = true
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
      this.env.releaseAudio && this.env.releaseAudio()
    } catch {}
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
    this.ready = false
    this.muted = false
    this.detector.reset()
    this.gated = false
    this.state = 'ended'
    if (!wasEnded || reason) this.ui.onEnded(reason, detail, code)
  }
}
