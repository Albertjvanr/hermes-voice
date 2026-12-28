// FIXTURE tests for the GPT-Live audio path: true playback analysis, bounded queue, VAD-driven playback flush, noise and
// backchannel handling, late audio, teardown. Fake clocks / audio contexts / sockets only: no browser, provider or network.
// They prove this app's own audio rules, not that the real GPT-Live service behaves as assumed.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { LiveController, makePcmPlayer, MAX_QUEUED_S, BARGE_SUSTAIN_MS } from '../static/live.js'
import { makeAnalyserTap } from '../static/analyser.js'

function fakeCtx({ amplitude = 0.125 } = {}) {
  const ctx = {
    state: 'running', currentTime: 0, destination: { name: 'destination' }, sources: [], analyser: null, amplitude, closed: false,
    resume() {},
    close() { this.closed = true },
    createAnalyser() {
      const a = { fftSize: 512, getFloatTimeDomainData: arr => arr.fill(ctx.amplitude), disconnect() { this.gone = true } }
      ctx.analyser = a
      return a
    },
    createBuffer(ch, n, rate) { return { duration: n / rate, getChannelData: () => new Float32Array(n) } },
    createBufferSource() {
      const s = {
        routes: [], stopped: false, started: null,
        connect(n) { this.routes.push(n) }, disconnect() { this.detached = true },
        start(t) { this.started = t }, stop() { this.stopped = true },
      }
      ctx.sources.push(s)
      return s
    },
  }
  return ctx
}
const pcm = (ms, rate = 16000) => new Int16Array(Math.round(rate * ms / 1000)).buffer

test('shared analyser tap computes the same level formula as the sentence player', () => {
  const ctx = fakeCtx({ amplitude: 0.25 })
  const tap = makeAnalyserTap(ctx)
  const src = { routes: [], connect(n) { this.routes.push(n) } }
  tap.connect(src)
  assert.deepEqual(src.routes, [ctx.analyser]) // read-only side branch only
  const f = tap.read()
  assert.equal(f.pcm[0], 0.25)
  assert.equal(f.level, 0.25 * 128 / 42 > 1 ? 1 : 0.25 * 128 / 42)
  assert.equal(makeAnalyserTap({}).read(), null) // no analyser support: nothing invented
})

test('live PCM player reports true playback amplitude from the audio it plays, and resets', () => {
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  assert.equal(p.readVisualization(), null)
  p.enqueue(pcm(200))
  const f = p.readVisualization()
  assert.equal(f.pcm[0], 0.125)
  assert.equal(f.level, 0.125 * 128 / 42)
  assert.deepEqual(ctx.sources[0].routes, [ctx.destination, ctx.analyser]) // audible route plus a silent analysis branch
  ctx.state = 'suspended'
  assert.equal(p.readVisualization(), null)
  ctx.state = 'running'
  p.stopAll()
  assert.equal(p.readVisualization(), null)
  p.enqueue(pcm(200))
  assert.ok(p.readVisualization())
  p.close()
  assert.equal(p.readVisualization(), null)
  assert.equal(ctx.analyser.gone, true)
})

test('visualization ends when the queued audio has played out', () => {
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  p.enqueue(pcm(200))
  ctx.currentTime = 0.1
  assert.ok(p.readVisualization())
  ctx.currentTime = 0.5 // past the end of the scheduled audio
  assert.equal(p.readVisualization(), null)
})

test('queue is strictly bounded INCLUDING the incoming chunk; underruns resync', () => {
  assert.equal(MAX_QUEUED_S, 2)
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  let overflowAt = -1
  for (let i = 0; i < 100 && overflowAt < 0; i++) if (p.enqueue(pcm(500)) === 'overflow') overflowAt = i
  assert.equal(overflowAt, 4) // 4 x 0.5 s = exactly the bound fits; the fifth would end at 2.5 s
  assert.ok(p.queuedSeconds() <= MAX_QUEUED_S)
  assert.equal(ctx.sources.length, 4)
  assert.equal(p.enqueue(pcm(10)), 'ignored') // latched: nothing more is scheduled after an overflow
  assert.equal(ctx.sources.length, 4)
  const q = makePcmPlayer({ createContext: () => fakeCtx() })
  q.stopAll()
  assert.equal(q.queuedSeconds(), 0)
  const ctx2 = fakeCtx()
  const r = makePcmPlayer({ createContext: () => ctx2 })
  ctx2.currentTime = 50
  assert.equal(r.enqueue(pcm(100)), 'ok')
  assert.ok(ctx2.sources.at(-1).started >= 50) // never scheduled in the past, never far in the future
  assert.ok(ctx2.sources.at(-1).started - 50 < 0.5)
})

test('one huge chunk is judged by its own duration: the scheduled END, not just the start', () => {
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  assert.equal(p.enqueue(pcm(30000)), 'overflow') // empty queue, 30 s in one chunk
  assert.equal(ctx.sources.length, 0)
  assert.equal(p.queuedSeconds(), 0)
  const q = makePcmPlayer({ createContext: () => fakeCtx() })
  assert.equal(q.enqueue(pcm(1500)), 'ok')
  assert.equal(q.enqueue(pcm(1000)), 'overflow') // starts at 1.5 s (< 2 s) but would END at 2.5 s
  assert.equal(q.isPlaying(), false) // the half reply is flushed, not left playing
  const w = makePcmPlayer({ createContext: () => fakeCtx() })
  assert.equal(w.enqueue(pcm(2000)), 'ok') // exactly the bound is fine
})

test('the bound frees up as audio plays, so normal real-time playback never overflows', () => {
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  for (let i = 0; i < 200; i++) { // 200 x 100 ms at real-time pacing = 20 s of speech
    assert.equal(p.enqueue(pcm(100)), 'ok')
    ctx.currentTime += 0.1
  }
  assert.ok(p.queuedSeconds() <= MAX_QUEUED_S)
})

test('nothing is scheduled after teardown, close or overflow', () => {
  const ctx = fakeCtx()
  const p = makePcmPlayer({ createContext: () => ctx })
  p.enqueue(pcm(100))
  p.close()
  assert.equal(p.enqueue(pcm(100)), 'ignored')
  assert.equal(ctx.sources.length, 1)
})

test('flush stops every queued source, ignores their old callbacks, and new audio plays afterwards', () => {
  const ctx = fakeCtx()
  let idle = 0
  const p = makePcmPlayer({ createContext: () => ctx, onIdle: () => idle++ })
  p.enqueue(pcm(300)); p.enqueue(pcm(300)); p.enqueue(pcm(300))
  const old = [...ctx.sources]
  assert.equal(p.flush(), 3)
  assert.ok(old.every(s => s.stopped))
  assert.equal(p.isPlaying(), false)
  assert.equal(p.readVisualization(), null)
  old.forEach(s => s.onended && s.onended())
  assert.equal(idle, 0) // callbacks of flushed audio can never act
  p.enqueue(pcm(300))
  assert.equal(p.isPlaying(), true)
  assert.ok(p.readVisualization())
  ctx.sources.at(-1).onended()
  assert.equal(idle, 1)
})

// ---- controller: VAD driven barge-in ----------------------------------------------------------------------------------
function rig({ muted = false } = {}) {
  const r = { now: 0, ctx: fakeCtx(), sockets: [], events: [], idle: 0, tracks: 0, calls: [], captures: [], gum: 0 }
  r.player = makePcmPlayer({ createContext: () => r.ctx, onIdle: () => r.call.playbackIdle() })
  const stream = { getTracks: () => [{ stop: () => r.tracks++ }] }
  const env = {
    getUserMedia: () => { r.gum++; return Promise.resolve(stream) },
    makeCapture: (s, onFrame) => { const c = { onFrame, stop() { this.stopped = true } }; r.captures.push(c); return c },
    openSocket: () => {
      const s = { readyState: 1, sent: [], send(x) { this.sent.push(x) }, close() { this.readyState = 3 } }
      r.sockets.push(s)
      return s
    },
    player: r.player, now: () => r.now,
    prepareAudio() {}, releaseAudio() {}, setInterval: () => 1, clearInterval() {},
  }
  const ui = {
    onState: s => r.events.push(['state', s]), onLiveTranscript: (ro, d) => r.events.push(['tx', ro, d]),
    onApproval() {}, onResolved() {}, onError: m => r.events.push(['error', m]), onEnded: (x, d) => r.events.push(['ended', x]),
    onInterrupted: () => r.events.push(['interrupted']),
  }
  r.call = new LiveController(env, ui)
  r.sock = () => r.sockets.at(-1)
  r.json = () => r.sock().sent.filter(x => typeof x === 'string').map(x => JSON.parse(x))
  r.recv = obj => r.sock().onmessage({ data: typeof obj === 'string' || obj instanceof ArrayBuffer ? obj : JSON.stringify(obj) })
  r.audio = ms => r.recv(pcm(ms))
  r.frame = level => r.captures.at(-1).onFrame(level, new Int16Array(320).buffer)
  /** feed `ms` of constant mic level in 20 ms frames */
  r.speak = (level, ms) => { for (let t = 0; t < ms; t += 20) { r.now += 20; r.frame(level) } }
  r.start = async () => {
    r.call.start({ csrf: 't' })
    r.sock().onopen()
    r.recv({ type: 'ready' })
    await new Promise(res => setTimeout(res, 0))
    if (muted) r.call.setMuted(true)
  }
  return r
}

test('sustained speech over playing audio flushes queued playback once, tells the server, and cancels nothing', async () => {
  const r = rig()
  await r.start()
  r.audio(1000); r.audio(1000)
  assert.equal(r.player.isPlaying(), true)
  const sources = [...r.ctx.sources]
  r.speak(0.5, 1600) // well past grace + sustain
  assert.ok(sources.every(s => s.stopped))
  assert.equal(r.player.isPlaying(), false)
  assert.equal(r.events.filter(e => e[0] === 'interrupted').length, 1)
  const out = r.json()
  assert.equal(out.filter(m => m.type === 'barge_in').length, 1)
  assert.ok(out.every(m => ['hello', 'barge_in', 'ping'].includes(m.type)), JSON.stringify(out)) // no end / cancel / interrupt
  assert.equal(r.call.state, 'listening')
  assert.equal(r.call.active, true)
})

test('a cough or brief sound over playback never flushes and never signals the server', async () => {
  const r = rig()
  await r.start()
  r.audio(1500)
  r.speak(0.02, 700) // quiet speaker bleed after the grace window
  r.speak(0.6, Math.max(20, BARGE_SUSTAIN_MS / 3)) // brief loud sound, well under the sustain window
  r.speak(0.02, 600)
  assert.ok(r.ctx.sources.every(s => !s.stopped))
  assert.equal(r.player.isPlaying(), true)
  assert.equal(r.json().filter(m => m.type === 'barge_in').length, 0)
  assert.equal(r.events.filter(e => e[0] === 'interrupted').length, 0)
})

test('speech while nothing is playing is ordinary turn-taking: no flush, no barge-in', async () => {
  const r = rig()
  await r.start()
  r.speak(0.02, 500)
  r.speak(0.6, 1200)
  assert.equal(r.json().filter(m => m.type === 'barge_in').length, 0)
  assert.equal(r.events.filter(e => e[0] === 'interrupted').length, 0)
})

test('late provider audio is dropped while the user is still talking, and playback resumes after silence settles', async () => {
  const r = rig()
  await r.start()
  r.audio(1500)
  r.speak(0.5, 1600)
  const before = r.ctx.sources.length
  r.audio(400) // in-flight audio of the response the user just cut off
  assert.equal(r.ctx.sources.length, before)
  assert.equal(r.player.isPlaying(), false)
  r.speak(0.01, 2000) // silence settles
  r.audio(400) // the provider's NEW reply
  assert.equal(r.ctx.sources.length, before + 1)
  assert.equal(r.player.isPlaying(), true)
  assert.equal(r.call.state, 'speaking')
})

test('the stale-audio gate is bounded even if the speech never ends', async () => {
  const r = rig()
  await r.start()
  r.audio(1500)
  r.speak(0.5, 1600)
  r.now += 10000
  r.audio(300)
  assert.equal(r.player.isPlaying(), true)
})

test('muted mic never triggers a flush, while playback and its orb data continue', async () => {
  const r = rig({ muted: true })
  await r.start()
  r.audio(1500)
  r.speak(0.5, 2000) // frames are not even processed while muted
  assert.equal(r.player.isPlaying(), true)
  assert.ok(r.ctx.sources.every(s => !s.stopped))
  assert.ok(r.player.readVisualization()) // muted playback still drives the orb
  assert.equal(r.json().filter(m => m.type === 'barge_in').length, 0)
})

test('old source callbacks after a flush cannot change state', async () => {
  const r = rig()
  await r.start()
  r.audio(1000)
  const old = r.ctx.sources[0]
  r.speak(0.5, 1600)
  const states = r.events.filter(e => e[0] === 'state').length
  old.onended && old.onended()
  assert.equal(r.events.filter(e => e[0] === 'state').length, states)
})

test('transcript: user speech and the assistant text so far both stay; the interruption is reported once', async () => {
  const r = rig()
  await r.start()
  r.recv({ type: 'live_transcript', role: 'assistant', delta: 'Here is a long answer', segment: 1 })
  r.audio(1500)
  r.speak(0.5, 1600)
  r.recv({ type: 'live_transcript', role: 'user', delta: 'wait', segment: 2 })
  const tx = r.events.filter(e => e[0] === 'tx')
  assert.deepEqual(tx.map(e => e[1]), ['assistant', 'user'])
  assert.equal(r.events.filter(e => e[0] === 'interrupted').length, 1)
})

// ---- teardown -----------------------------------------------------------------------------------------------------------
test('foreground loss while connecting never requests the microphone and a late ready is ignored', async () => {
  const r = rig()
  r.call.start({ csrf: 't' })
  const s = r.sock()
  const late = s.onmessage
  r.call.foregroundLost()
  late({ data: JSON.stringify({ type: 'ready' }) })
  await new Promise(res => setTimeout(res, 0))
  assert.equal(r.gum, 0)
  assert.equal(r.call.active, false)
})

test('foreground loss during the permission prompt discards the stream, the player and any audio that arrives later', async () => {
  const r = rig()
  r.call.start({ csrf: 't' })
  r.sock().onopen()
  const late = r.sock().onmessage
  r.recv({ type: 'ready' })
  r.call.foregroundLost()
  await new Promise(res => setTimeout(res, 0))
  assert.ok(r.tracks >= 1)
  assert.equal(r.captures.length, 0)
  const n = r.ctx.sources.length
  late({ data: pcm(300) })
  assert.equal(r.ctx.sources.length, n)
})

test('teardown stops queued playback and resets the barge-in state for the next call', async () => {
  const r = rig()
  await r.start()
  r.audio(1500)
  r.speak(0.5, 1600)
  r.call.end()
  assert.equal(r.player.isPlaying(), false)
  assert.equal(r.player.readVisualization(), null)
  assert.equal(r.ctx.closed, true)
})

// ---- wiring guards ----------------------------------------------------------------------------------------------------
test('the sentence player and the Live player share one analyser implementation; the app marks interruptions', () => {
  const live = readFileSync(new URL('../static/live.js', import.meta.url), 'utf8')
  const playback = readFileSync(new URL('../static/playback.js', import.meta.url), 'utf8')
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.match(live, /from '\.\/analyser\.js'/)
  assert.match(playback, /from '\.\/analyser\.js'/)
  assert.doesNotMatch(live, /readVisualization:\s*\(\)\s*=>\s*null/)
  assert.match(app, /onInterrupted/)
})

test('transcript store marks the newest assistant line interrupted once and starts a new line afterwards', async () => {
  const { Transcripts } = await import('../static/quick.js')
  const t = new Transcripts()
  t.merge('live', 'assistant', 'Here is', 1)
  t.merge('live', 'user', 'wait', 2)
  assert.equal(t.markInterrupted('live'), true)
  assert.equal(t.markInterrupted('live'), true)
  t.merge('live', 'assistant', 'Sure.', 1) // same segment id after the cut: must NOT extend the interrupted line
  const lines = t.get('live')
  assert.equal(lines[0].text, 'Here is [interrupted]')
  assert.equal(lines.at(-1).text, 'Sure.')
  assert.equal(new Transcripts().markInterrupted('live'), false)
})

// ---- overflow controller ----------------------------------------------------------------------------------------------
test('playback overflow ends the call explicitly: one end message, one socket teardown, one ended status, no stray audio', async () => {
  const r = rig()
  await r.start()
  r.audio(1500)
  r.audio(1000) // would end at 2.5 s
  const sock = r.sock()
  assert.equal(r.call.active, false)
  assert.equal(sock.readyState, 3) // socket closed
  assert.equal(r.json().filter(m => m.type === 'end').length, 1)
  assert.deepEqual(r.events.filter(e => e[0] === 'ended'), [['ended', 'playback_overflow']])
  assert.ok(r.ctx.sources.every(s => s.stopped)) // the partial reply is not left playing
  assert.equal(r.ctx.closed, true)
  const n = r.ctx.sources.length
  assert.equal(sock.onmessage, null) // handlers detached: nothing arriving afterwards can act
  r.call._onMessage(sock, 0, pcm(100)) // even a forced late frame is refused
  r.call.end()
  r.call.foregroundLost()
  assert.equal(r.ctx.sources.length, n)
  assert.equal(r.json().filter(m => m.type === 'end').length, 1)
  assert.equal(r.events.filter(e => e[0] === 'ended').length, 1)
  assert.equal(r.tracks, 1) // microphone released
})

test('overflow copy exists and explains the stop', async () => {
  const { LIVE_ENDED_COPY } = await import('../static/live.js')
  assert.match(LIVE_ENDED_COPY.playback_overflow, /faster than it could be played/)
})
