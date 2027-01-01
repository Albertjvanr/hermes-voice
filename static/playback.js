// Sentence playback queue. Browser APIs are injected so ordering/priming/close are unit-tested in node.
//
// * prime() must be called synchronously from the Start button's click handler: iOS only lets an
//   AudioContext run (and play its first sound) when it is created/resumed inside a user gesture, and TTS
//   audio arrives asynchronously long after the gesture ended.
// * Sentences play in ARRIVAL order. Each enqueue reserves a slot immediately; decodeAudioData resolves in
//   any order, but a slot only plays when every earlier slot has decoded (or failed).
// * stopAll() bumps an epoch so a decode that finishes after a barge-in is dropped.
// * close() is idempotent and final: a closed player never creates a new context.

import { makeAnalyserTap } from './analyser.js'
import { rates } from './speed.js?v=quick-pause-1'

export function makePlayer({ createContext, onIdle, onStart, rate = 1 }) {
  if (!rates.includes(rate)) rate = 1
  let ctx = null
  let tap = null
  let pitch = null
  let closed = false
  let epoch = 0
  let current = null
  let currentSlot = null
  let startedAt = 0
  let paused = false
  let heardTurn = null
  let completed = ''
  let partial = ''
  let slots = [] // { audio: AudioBuffer|null, failed: bool }, in arrival order

  function ensure() {
    if (closed) return null
    if (!ctx) {
      ctx = createContext()
      tap = makeAnalyserTap(ctx)
      preparePitch(ctx)
    }
    return ctx
  }

  // Optional speech processing must never delay gesture priming or block a reply.
  async function preparePitch(c) {
    if (!c.audioWorklet) return
    try {
      await c.audioWorklet.addModule('/static/pitch-worklet.js?v=public-1')
      if (closed) return
      const node = new AudioWorkletNode(c, 'hermes-voice-pitch', { outputChannelCount: [1] })
      node.onprocessorerror = () => {
        if (closed) return
        node.disconnect()
        pitch = null
        if (current) { current.disconnect(); connect(current) }
      }
      node.parameters.get('rate').value = rate
      node.connect(c.destination)
      tap.connect(node)
      pitch = node
      if (current) { current.disconnect(); connect(current) }
    } catch {} // Native playbackRate still works without pitch correction.
  }

  function connect(src) {
    if (pitch) src.connect(pitch)
    else { src.connect(ctx.destination); tap.connect(src) }
  }

  function applyRate(src) {
    if (src.playbackRate) src.playbackRate.value = rate
    if (pitch) pitch.parameters.get('rate').value = rate
  }

  // Offsets are decoded audio seconds. Settle each interval at its OLD speed.
  function checkpoint() {
    const now = ctx.currentTime || 0
    currentSlot.offset = Math.min(currentSlot.audio.duration || Infinity,
      currentSlot.offset + Math.max(0, now - startedAt) * rate)
    startedAt = now
  }

  function resume(c) {
    try {
      const p = c.resume && c.resume()
      if (p && p.catch) p.catch(() => {})
    } catch {}
  }

  function pump() {
    if (paused || current || !ctx) return
    while (slots.length && slots[0].failed) slots.shift()
    if (!slots.length) return onIdle && onIdle()
    const head = slots[0]
    if (!head.audio) return // earlier sentence still decoding: wait, never skip ahead
    slots.shift()
    const src = ctx.createBufferSource()
    src.buffer = head.audio
    applyRate(src)
    connect(src)
    current = src
    currentSlot = head
    startedAt = ctx.currentTime || 0
    if (head.meta?.turn !== heardTurn) {
      heardTurn = head.meta?.turn
      completed = ''
      partial = ''
    }
    src.onended = () => {
      if (current !== src) return
      current = null
      currentSlot = null
      partial = head.meta?.more ? head.meta.text || '' : ''
      if (!head.meta?.more) completed = (completed + ' ' + (head.meta?.text || '')).trim().slice(-4000)
      src.disconnect?.()
      pump()
    }
    src.start(0, head.offset || 0)
    onStart?.()
  }

  return {
    setRate(next) {
      if (closed || next === rate || !rates.includes(next)) return
      if (current) checkpoint()
      rate = next
      if (current) applyRate(current)
    },
    /** Call synchronously inside the user gesture. */
    prime() {
      const c = ensure()
      if (!c) return
      resume(c)
      try { // a one-sample silent buffer is what unlocks output on iOS
        const s = c.createBufferSource()
        s.buffer = c.createBuffer(1, 1, 22050)
        s.connect(c.destination)
        s.start(0)
      } catch {}
    },
    suspended: () => !!ctx && ['suspended','interrupted'].includes(ctx.state),
    isPlaying: () => current !== null || slots.length > 0,
    hasSource: () => current !== null,
    heard() {
      const slot = currentSlot || (paused ? slots[0] : null)
      return { turn: heardTurn, completed, partial: (slot?.offset || currentSlot) ? slot?.meta?.text || '' : partial }
    },
    pause() {
      if (closed || paused) return
      paused = true
      if (current) {
        const src = current
        checkpoint()
        slots.unshift(currentSlot)
        current = currentSlot = null
        src.onended = null
        try { src.stop(); src.disconnect?.() } catch {}
      }
    },
    resume() {
      if (closed) return
      paused = false
      if (ctx) resume(ctx)
      pump()
    },
    readVisualization() {
      if (!current || !tap || ctx.state === 'suspended') return null
      return tap.read()
    },
    enqueue(buf, meta) {
      const c = ensure()
      if (!c) return
      resume(c)
      const mine = epoch
      const slot = { audio: null, failed: false, meta, offset: 0 }
      slots.push(slot)
      let decoded
      try {
        decoded = Promise.resolve(c.decodeAudioData(buf.slice(0)))
      } catch (e) {
        decoded = Promise.reject(e)
      }
      decoded.then(
        audio => {
          if (mine !== epoch) return
          slot.audio = audio
          pump()
        },
        () => {
          if (mine !== epoch) return
          slot.failed = true
          pump()
        }
      )
    },
    stopAll() {
      epoch++
      paused = false
      currentSlot = null
      heardTurn = null
      completed = ''
      partial = ''
      slots = []
      if (current) {
        const c = current
        current = null
        try { c.onended = null; c.stop(); c.disconnect() } catch {}
      }
    },
    close() {
      if (closed) return
      this.stopAll()
      closed = true
      const c = ctx
      pitch?.disconnect()
      pitch = null
      tap?.dispose()
      tap = null
      ctx = null
      if (c) {
        try {
          const p = c.close()
          if (p && p.catch) p.catch(() => {})
        } catch {}
      }
    },
  }
}
