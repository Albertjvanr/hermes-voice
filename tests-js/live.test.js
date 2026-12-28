// FIXTURE tests for the GPT-Live trial browser lifecycle. Fake sockets/streams/contexts only: no browser, provider or
// network. They prove this app's ordering and teardown rules, not that the real GPT-Live service works.
import test from 'node:test'
import assert from 'node:assert/strict'

import { ENGINE_LABELS, LIVE_ENDED_COPY, LiveController, engineLabel, liveButtonState, liveStatusText, makePcmPlayer } from '../static/live.js'
import { Transcripts } from '../static/quick.js'

const ALLOWED_OUT = new Set(['hello', 'ping', 'mute', 'end', 'approval', 'barge_in'])

function harness({ gum } = {}) {
  const h = { sockets: [], tracksStopped: 0, captures: [], events: [], played: [], gum: 0, intervals: [], cleared: 0, calls: [] }
  const stream = { getTracks: () => [{ stop: () => h.tracksStopped++ }] }
  const env = {
    getUserMedia: gum ? (...a) => { h.gum++; return gum(...a) } : () => { h.gum++; return Promise.resolve(stream) },
    makeCapture: (s, onFrame) => {
      const c = { onFrame, stopped: false, stop() { this.stopped = true } }
      h.captures.push(c)
      return c
    },
    openSocket: () => {
      const s = { readyState: 1, sent: [], send(x) { this.sent.push(x) }, close() { this.readyState = 3; this.closed = true } }
      h.sockets.push(s)
      return s
    },
    player: { enqueue: b => h.played.push(b), stopAll: () => h.calls.push('stopAll'), isPlaying: () => false, close: () => h.calls.push('playerClose') },
    prepareAudio: () => h.calls.push('prepare'),
    releaseAudio: () => h.calls.push('release'),
    setInterval: (f, ms) => { h.intervals.push(ms); return 7 },
    clearInterval: () => { h.cleared++ },
  }
  const ui = {
    onState: (s, info) => h.events.push(['state', s]),
    onLiveTranscript: (r, d, seg) => h.events.push(['tx', r, d, seg]),
    onApproval: m => h.events.push(['approval', m.request_id]),
    onResolved: id => h.events.push(['resolved', id]),
    onError: (m, code) => h.events.push(['error', m, code]),
    onEnded: (r, d, code) => h.events.push(['ended', r, code]),
  }
  h.call = new LiveController(env, ui)
  h.stream = stream
  h.sock = () => h.sockets.at(-1)
  h.open = () => h.sock().onopen()
  h.recv = (s, obj, handler = s.onmessage) => handler({ data: typeof obj === 'string' || obj instanceof ArrayBuffer ? obj : JSON.stringify(obj) })
  h.json = s => s.sent.filter(x => typeof x === 'string').map(x => JSON.parse(x))
  h.ended = () => h.events.filter(e => e[0] === 'ended')
  return h
}
const tick = () => new Promise(r => setTimeout(r, 0))

test('start opens the socket and sends only a fixed hello; the microphone is NOT requested yet', async () => {
  const h = harness()
  h.call.start({ csrf: 'tok' })
  assert.deepEqual(h.calls, ['prepare']) // audio primed inside the gesture
  h.open()
  assert.deepEqual(h.json(h.sock()), [{ type: 'hello', csrf: 'tok', mode: 'live' }])
  await tick()
  assert.equal(h.gum, 0)
})

test('provider/credit/quota failure before ready never reaches the microphone', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  h.recv(h.sock(), { type: 'error', message: 'The Live provider account has no credit left, so Live cannot start.', code: 'credit_balance_exhausted' })
  h.recv(h.sock(), { type: 'closed', reason: 'live_unavailable', code: 'credit_balance_exhausted' })
  await tick()
  assert.equal(h.gum, 0)
  assert.equal(h.captures.length, 0)
  assert.deepEqual(h.ended(), [['ended', 'live_unavailable', 'credit_balance_exhausted']])
  assert.ok(h.sock().closed)
  assert.ok(h.events.some(e => e[0] === 'error' && e[2] === 'credit_balance_exhausted'))
  assert.ok(LIVE_ENDED_COPY.live_unavailable.includes('unchanged')) // honest: no silent engine swap
})

test('ready triggers exactly one microphone request, then frames flow as binary; frames before ready are not sent', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  h.recv(h.sock(), { type: 'ready', mode: 'live' })
  h.recv(h.sock(), { type: 'ready', mode: 'live' }) // duplicate ignored
  await tick()
  assert.equal(h.gum, 1)
  assert.equal(h.captures.length, 1)
  assert.deepEqual(h.intervals, [5000])
  const pcm = new Int16Array([1, 2, 3]).buffer
  h.captures[0].onFrame(0.2, pcm)
  assert.equal(h.sock().sent.at(-1), pcm)
  assert.equal(h.call.state, 'listening')
})

test('late permission grant after End or background is discarded and the tracks are stopped', async () => {
  for (const finish of [c => c.end(), c => c.foregroundLost()]) {
    let grant
    const h = harness({ gum: () => new Promise(r => { grant = r }) })
    h.call.start({ csrf: 'c' })
    h.open()
    h.recv(h.sock(), { type: 'ready' })
    await tick()
    finish(h.call)
    grant(h.stream)
    await tick()
    assert.equal(h.tracksStopped, 1)
    assert.equal(h.captures.length, 0)
    assert.equal(h.call.active, false)
  }
})

test('a late ready from a replaced call cannot request the microphone', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  const old = h.sock()
  const oldHandler = old.onmessage // a message already in flight when the call ended
  h.call.end()
  h.call.start({ csrf: 'c' })
  h.recv(old, { type: 'ready' }, oldHandler) // setup response for the first call arrives after the restart
  await tick()
  assert.equal(h.gum, 0)
  h.open()
  h.recv(h.sock(), { type: 'ready' })
  await tick()
  assert.equal(h.gum, 1)
})

test('mic denied after ready ends the call with the reason (help text is the UI\'s)', async () => {
  const h = harness({ gum: () => Promise.reject(Object.assign(new Error('x'), { name: 'NotAllowedError' })) })
  h.call.start({ csrf: 'c' })
  h.open()
  h.recv(h.sock(), { type: 'ready' })
  await tick()
  assert.deepEqual(h.ended()[0].slice(0, 2), ['ended', 'mic_denied'])
  assert.ok(h.sock().closed)
})

test('foreground loss releases mic, audio and socket, tells the server, and never resumes', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  const s = h.sock()
  const late = s.onmessage
  h.recv(s, { type: 'ready' })
  await tick()
  h.call.foregroundLost()
  assert.equal(h.tracksStopped, 1)
  assert.ok(h.captures[0].stopped)
  assert.ok(s.closed)
  assert.ok(h.json(s).some(m => m.type === 'end'))
  assert.equal(h.cleared, 1)
  assert.deepEqual(h.ended()[0].slice(0, 2), ['ended', 'background'])
  h.recv(s, { type: 'ready' }, late) // nothing can wake it
  await tick()
  assert.equal(h.gum, 1)
  assert.equal(h.call.active, false)
})

test('mute stops sending audio and tells the server; unmute resumes', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  h.recv(h.sock(), { type: 'ready' })
  await tick()
  const before = h.sock().sent.length
  h.call.setMuted(true)
  h.captures[0].onFrame(0.5, new Int16Array(2).buffer)
  assert.equal(h.sock().sent.length, before + 1) // only the mute message
  assert.deepEqual(h.json(h.sock()).at(-1), { type: 'mute', muted: true })
  assert.equal(h.call.state, 'muted')
  h.call.setMuted(false)
  h.captures[0].onFrame(0.5, new Int16Array(2).buffer)
  assert.ok(h.sock().sent.at(-1) instanceof ArrayBuffer)
})

test('binary from the server is playback only after ready; transcripts/approvals are forwarded; nothing after end', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  const s = h.sock()
  h.recv(s, new ArrayBuffer(8))
  assert.equal(h.played.length, 0)
  h.recv(s, { type: 'ready' })
  h.recv(s, new ArrayBuffer(8))
  assert.equal(h.played.length, 1)
  h.recv(s, { type: 'live_transcript', role: 'user', delta: 'hi', segment: 1 })
  h.recv(s, { type: 'live_transcript', role: 'system', delta: 'ignored', segment: 1 })
  h.recv(s, { type: 'approval', request_id: 'a1', choices: ['once', 'deny'] })
  assert.deepEqual(h.events.filter(e => e[0] === 'tx'), [['tx', 'user', 'hi', 1]])
  h.call.respondApproval('a1', 'deny')
  assert.deepEqual(h.json(s).at(-1), { type: 'approval', request_id: 'a1', choice: 'deny' })
  const late = s.onmessage
  h.call.end()
  h.recv(s, new ArrayBuffer(8), late)
  assert.equal(h.played.length, 1)
})

test('the browser only ever sends the fixed allow-list of message types', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  h.recv(h.sock(), { type: 'ready' })
  await tick()
  h.call.setMuted(true)
  h.call.setMuted(false)
  h.call.respondApproval('r', 'once')
  h.call.end()
  for (const m of h.json(h.sock())) assert.ok(ALLOWED_OUT.has(m.type), m.type)
  assert.equal(typeof h.call.sendEvent, 'undefined')
})

test('connection loss after start ends the call; closed with a server reason is honoured', async () => {
  const h = harness()
  h.call.start({ csrf: 'c' })
  h.open()
  const s = h.sock()
  h.recv(s, { type: 'ready' })
  await tick()
  s.onclose()
  assert.equal(h.ended()[0][1], 'connection_lost')
  const g = harness()
  g.call.start({ csrf: 'c' })
  g.open()
  g.recv(g.sock(), { type: 'closed', reason: 'live_cleared' })
  assert.equal(g.ended()[0][1], 'live_cleared')
})

test('status text and button state: honest, fail-closed, no auto fallback wording', () => {
  assert.equal(liveButtonState(null, null, false).disabled, true)
  assert.equal(liveButtonState({ available: false }, null, false).disabled, true)
  assert.equal(liveButtonState({ available: true }, null, false).disabled, false)
  assert.equal(liveButtonState({ available: true }, 'normal', false).disabled, true)
  assert.equal(liveButtonState({ available: true }, null, true).disabled, true)
  assert.equal(liveButtonState({ available: false }, 'live', false).text, 'End Live trial')
  assert.match(liveStatusText({ available: false, message: 'cannot be enabled', detail: 'no credit left' }), /no credit left/)
  assert.match(liveStatusText(null), /unavailable/)
  assert.match(engineLabel('live'), /GPT-Live/)
  assert.match(engineLabel('normal'), /chained/)
  assert.match(engineLabel('quick'), /chained/)
  assert.equal(Object.keys(ENGINE_LABELS).length, 3)
})

test('Transcripts.merge extends the same speaker segment and starts new lines otherwise; clear drops live only when asked', () => {
  const t = new Transcripts()
  t.merge('live', 'user', 'what is ', 1)
  t.merge('live', 'user', 'the time', 1)
  t.merge('live', 'assistant', 'One moment', 2)
  t.merge('live', 'user', 'thanks', 3)
  assert.deepEqual(t.get('live').map(l => [l.role, l.text]), [['user', 'what is the time'], ['assistant', 'One moment'], ['user', 'thanks']])
  t.add('quick', 'user', 'q')
  t.clear('live')
  assert.equal(t.get('live').length, 0)
  assert.equal(t.get('quick').length, 1)
  t.clear()
  assert.equal(t.get('quick').length, 0)
})

function fakeAudio() {
  const sources = []
  const ctx = {
    currentTime: 0, destination: {}, closed: false,
    resume: () => Promise.resolve(),
    close() { this.closed = true; return Promise.resolve() },
    createBuffer: (ch, n, rate) => ({ duration: n / rate, getChannelData: () => new Float32Array(n) }),
    createBufferSource() {
      const s = { started: null, stopped: false, connect() {}, start(t) { this.started = t }, stop() { this.stopped = true } }
      sources.push(s)
      return s
    },
  }
  return { ctx, sources }
}

test('PCM player schedules chunks back-to-back, goes idle once, and stopAll drops queued audio', () => {
  const { ctx, sources } = fakeAudio()
  let idle = 0
  const p = makePcmPlayer({ createContext: () => ctx, onIdle: () => idle++, rate: 16000 })
  p.enqueue(new Int16Array(1600).buffer) // 0.1 s
  p.enqueue(new Int16Array(1600).buffer)
  assert.equal(sources[0].started, 0)
  assert.ok(Math.abs(sources[1].started - 0.1) < 1e-9)
  assert.equal(p.isPlaying(), true)
  sources[0].onended()
  assert.equal(idle, 0)
  sources[1].onended()
  assert.equal(idle, 1)
  assert.equal(p.isPlaying(), false)
  p.enqueue(new Int16Array(160).buffer)
  p.stopAll()
  assert.ok(sources[2].stopped)
  assert.equal(p.isPlaying(), false)
  assert.equal(idle, 1) // a cancelled chunk never reports idle
  p.close()
  assert.ok(ctx.closed)
  p.enqueue(new Int16Array(160).buffer)
  assert.equal(sources.length, 3) // closed player ignores audio
})

test('PCM player bounds the queue strictly instead of queueing without bound and ignores empty/odd chunks safely', () => {
  const { ctx, sources } = fakeAudio()
  const p = makePcmPlayer({ createContext: () => ctx, rate: 16000 })
  for (let i = 0; i < 40; i++) p.enqueue(new Int16Array(16000).buffer) // 1 s each
  assert.ok(sources.length <= 2) // strict 2 s total bound; the rest is an explicit overflow, not a silent drop
  const q = makePcmPlayer({ createContext: () => fakeAudio().ctx })
  q.enqueue(new ArrayBuffer(0))
  q.enqueue(new ArrayBuffer(1))
  q.enqueue(new Uint8Array(3).buffer) // odd length: trailing byte dropped, no throw
  assert.equal(q.isPlaying(), true)
})

import { readFileSync } from 'node:fs'
test('wiring: the Live button starts only when the server reported Live available; Quick/normal handlers untouched', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  const live = readFileSync(new URL('../static/live.js', import.meta.url), 'utf8')
  assert.match(app, /function startLive\(\) \{[^}]*liveStatus && liveStatus\.available/)
  assert.equal((live.match(/this\.env\.getUserMedia\(/g) || []).length, 1)
  assert.match(live, /_openMic\(gen\) \/\/ the ONLY place/)
  assert.doesNotMatch(live, /startCall|mode: 'quick'|mode: 'normal'/) // no fallback to another engine
  assert.match(app, /\$\('quickCall'\)\.onclick[\s\S]*startCall\('quick'\)/)
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  assert.match(html, /id="liveSection"[^>]*\bhidden\b/)
  assert.match(html, /id="liveCall"[^>]*\bdisabled\b/) // disabled in static markup: needs a server-reported 'available'
})

test('unavailable Live status is shown even with the trial flag off (no hiding on enabled_flag)', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.doesNotMatch(app, /liveSection'\)\.hidden = !\(liveStatus && liveStatus\.enabled_flag\)/)
  assert.match(app, /\$\('liveSection'\)\.hidden = !liveStatus/)
  // a failed status read becomes a visible, disabled "unavailable" state, never a silently hidden section
  assert.match(app, /catch \{[\s\S]{0,200}liveStatus = \{ available: false[\s\S]{0,120}status unavailable/)
  const off = {
    enabled_flag: false, available: false, state: 'disabled',
    message: 'Live trial is off. Quick Call (the chained engine) is unchanged.',
    detail: 'Live does not yet read Hermes\' real persona and memory. The Live provider account has no credit left, so Live cannot start.',
  }
  const text = liveStatusText(off)
  assert.match(text, /Live trial is off/)
  assert.match(text, /no credit left/)
  assert.match(text, /persona and memory/)
  assert.deepEqual(liveButtonState(off, null, false), { disabled: true, text: 'Live trial' })
  assert.equal(liveButtonState({ ...off, enabled_flag: true, state: 'unverified_provider_acceptance' }, null, false).disabled, true)
})
