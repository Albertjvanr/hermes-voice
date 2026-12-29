// FIXTURE tests: fake streams, sockets, clock and player. No browser, no live gateway, no inference.
import test from 'node:test'
import assert from 'node:assert/strict'

import { CallController, HEARTBEAT_MS } from '../static/call.js'
import { PRE_ROLL_MS, TurnDetector } from '../static/vad.js'

const FRAME_MS = 20
const QUIET = 0.01
const LOUD = 0.5

function harness({ gum } = {}) {
  const h = { t: 0, sockets: [], tracksStopped: 0, captures: [], intervals: new Map(), nextTimer: 1, events: [], played: [], stopAll: 0, closed: 0, playing: false }
  const stream = { getTracks: () => [{ stop: () => h.tracksStopped++ }] }
  h.gumResolvers = []
  const env = {
    getUserMedia: gum || (() => Promise.resolve(stream)),
    makeCapture: (s, onFrame) => {
      const c = { onFrame, stopped: false, stop() { this.stopped = true } }
      h.captures.push(c)
      return c
    },
    openSocket: () => {
      const s = { readyState: 1, sent: [], send(x) { this.sent.push(x) }, close() { this.closedFlag = true; this.readyState = 3 } }
      h.sockets.push(s)
      return s
    },
    player: {
      pause: () => { h.paused = true },
      resume: () => { h.paused = false },
      enqueue: (buf, meta) => h.played.push({ buf, meta }),
      stopAll: () => { h.stopAll++; h.playing = false },
      isPlaying: () => h.playing,
      close: () => h.closed++,
    },
    now: () => h.t,
    setInterval: fn => { const id = h.nextTimer++; h.intervals.set(id, fn); return id },
    clearInterval: id => h.intervals.delete(id),
  }
  const ui = {
    onDraft: (text, status) => h.events.push(['draft', text, status]),
    onChoices: choices => h.events.push(['choices', choices]),
    onAudio: frame => h.events.push(['audio', frame]),
    onState: s => h.events.push(['state', s]),
    onTranscript: (r, t) => h.events.push(['transcript', r, t]),
    onApproval: a => h.events.push(['approval', a]),
    onResolved: id => h.events.push(['resolved', id]),
    onError: m => h.events.push(['error', m]),
    onEnded: r => h.events.push(['ended', r]),
  }
  h.call = new CallController(env, ui, { silenceMs: 400 })
  h.stream = stream
  h.frame = (level, n = 1) => {
    for (let i = 0; i < n; i++) {
      h.t += FRAME_MS
      h.captures.at(-1).onFrame(level, new Int16Array([Math.round(level * 1000), h.t % 30000]))
    }
  }
  h.json = s => s.sent.filter(x => typeof x === 'string').map(x => JSON.parse(x))
  h.start = async () => {
    await h.call.start({ profile: 'alpha', sessionId: null, csrf: 'c' })
    h.sockets[0].onopen()
    h.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 's1' }) })
    h.frame(QUIET, 30) // calibrate the noise floor
  }
  return h
}

test('visual audio is gated, resets on mute/end/disconnect, and ignores old capture', async () => {
  const h = harness()
  await h.call.start({ profile: 'alpha', csrf: 'c' })
  h.frame(LOUD)
  assert.equal(h.events.filter(e => e[0] === 'audio').length, 0)
  msg(h, { type: 'ready', session_id: 's1' })
  h.frame(LOUD)
  assert.equal(h.events.at(-1)[0], 'audio')
  h.call.setMuted(true)
  assert.ok(h.events.some(e => e[0] === 'audio' && e[1] === null))
  const n = h.events.length
  h.frame(LOUD)
  assert.equal(h.events.length, n)
  h.call.setMuted(false)
  const old = h.captures[0]
  h.call.end()
  assert.equal(h.events.filter(e => e[0] === 'audio').at(-1)[1], null)
  await h.call.start({ profile: 'alpha', csrf: 'c' })
  const count = h.events.length
  old.onFrame(LOUD, new ArrayBuffer(640))
  assert.equal(h.events.length, count)
  h.sockets.at(-1).onclose()
  assert.equal(h.events.filter(e => e[0] === 'audio').at(-1)[1], null)
})

const msg = (h, o) => h.sockets[0].onmessage({ data: typeof o === 'string' || o instanceof ArrayBuffer ? o : JSON.stringify(o) })

test('hello carries csrf+profile and heartbeat pings run', async () => {
  const h = harness()
  await h.start()
  assert.deepEqual(h.json(h.sockets[0])[0], { type: 'hello', csrf: 'c', profile: 'alpha', session_id: null })
  assert.equal(h.intervals.size, 1)
  ;[...h.intervals.values()][0]()
  assert.equal(h.json(h.sockets[0]).at(-1).type, 'ping')
  assert.equal(HEARTBEAT_MS, 5000)
})

test('getUserMedia race: backgrounded while the permission prompt is pending releases the late stream', async () => {
  let resolve
  const h = harness({ gum: () => new Promise(r => (resolve = r)) })
  const p = h.call.start({ profile: 'alpha', csrf: 'c' })
  h.call.foregroundLost()
  resolve(h.stream)
  await p
  assert.equal(h.tracksStopped, 1, 'late stream tracks stopped')
  assert.equal(h.sockets.length, 0, 'no socket opened')
  assert.equal(h.captures.length, 0, 'no capture started')
  assert.equal(h.call.active, false)
})

test('getUserMedia race: end then immediately start again only honours the newest start', async () => {
  const resolvers = []
  const h = harness({ gum: () => new Promise(r => resolvers.push(r)) })
  const first = h.call.start({ profile: 'alpha', csrf: 'c' })
  h.call.end()
  const second = h.call.start({ profile: 'alpha', csrf: 'c' })
  resolvers[0](h.stream)
  await first
  assert.equal(h.sockets.length, 0, 'stale start must not open anything')
  assert.equal(h.tracksStopped, 1)
  resolvers[1](h.stream)
  await second
  assert.equal(h.sockets.length, 1)
  assert.equal(h.call.active, true)
})

test('permission denied ends the call without a socket', async () => {
  const h = harness({ gum: () => Promise.reject(new Error('denied')) })
  await h.call.start({ profile: 'alpha', csrf: 'c' })
  assert.equal(h.sockets.length, 0)
  assert.ok(h.events.some(e => e[0] === 'ended' && e[1] === 'mic_denied'))
})

test('foreground loss releases tracks, capture, player and socket and never resumes', async () => {
  const h = harness()
  await h.start()
  h.call.foregroundLost()
  assert.equal(h.tracksStopped, 1)
  assert.equal(h.captures[0].stopped, true)
  assert.equal(h.sockets[0].closedFlag, true)
  assert.equal(h.intervals.size, 0, 'heartbeat cleared')
  assert.ok(h.stopAll >= 1 && h.closed >= 1, 'playback stopped and audio context closed')
  assert.ok(h.events.some(e => e[0] === 'ended' && e[1] === 'background'))
  // nothing comes back to life on its own
  const sentBefore = h.sockets[0].sent.length
  h.frame(LOUD, 30)
  assert.equal(h.sockets.length, 1)
  assert.equal(h.sockets[0].sent.length, sentBefore)
  assert.equal(h.call.active, false)
})

test('silence ends the turn naturally; pre-roll precedes the onset', async () => {
  const h = harness()
  await h.start()
  h.frame(LOUD, 12) // speech onset after the 160 ms sustained window
  const sent = h.sockets[0].sent
  const startIdx = sent.findIndex(x => typeof x === 'string' && JSON.parse(x).type === 'utterance_start')
  assert.ok(startIdx > 0, 'utterance_start sent')
  assert.ok(sent.slice(startIdx + 1).some(x => typeof x !== 'string'), 'audio (pre-roll + live) follows start')
  const before = h.json(h.sockets[0]).filter(m => m.type === 'utterance_end').length
  assert.equal(before, 0)
  h.frame(QUIET, 10) // 200 ms of quiet: not enough
  assert.equal(h.json(h.sockets[0]).filter(m => m.type === 'utterance_end').length, 0)
  h.frame(QUIET, 15) // past silenceMs (400)
  assert.equal(h.json(h.sockets[0]).filter(m => m.type === 'utterance_end').length, 1)
  assert.equal(h.call.state, 'thinking')
})

test('pre-roll window is bounded', () => {
  assert.equal(PRE_ROLL_MS, 900)
})

test('full-duplex barge-in: mic keeps monitoring during playback, audio cut at once, utterance flagged interrupted', async () => {
  const h = harness()
  await h.start()
  // agent starts speaking
  msg(h, { type: 'tts', turn: 3, seq: 1 })
  msg(h, new ArrayBuffer(8)) // binary audio frame arrives as non-string
  assert.equal(h.played.length, 1)
  h.playing = true
  h.frame(QUIET, 30) // speaker bleed at floor level must not trip anything
  assert.equal(h.stopAll, 0)
  h.frame(0.1, 40) // moderate bleed below the playback clamp
  assert.equal(h.stopAll, 0, 'bleed alone cannot barge in')
  h.frame(LOUD, 25)
  assert.equal(h.paused, true, 'playback paused recoverably')
  assert.equal(h.stopAll, 0, 'VAD alone does not discard audio')
  const types = h.json(h.sockets[0]).map(m => m.type)
  assert.ok(types.indexOf('speech_probe') > -1)
  assert.ok(types.indexOf('speech_probe') < types.indexOf('utterance_start'), 'probe before utterance')
  const start = h.json(h.sockets[0]).find(m => m.type === 'utterance_start')
  assert.equal(start.interrupted, true)
  // pre-roll bytes were delivered right after the start marker
  const sent = h.sockets[0].sent
  const si = sent.findIndex(x => typeof x === 'string' && JSON.parse(x).type === 'utterance_start')
  assert.ok(typeof sent[si + 1] !== 'string', 'first thing after start is audio (pre-roll)')
})

test('barge-in while the agent is only thinking also interrupts', async () => {
  const h = harness()
  await h.start()
  h.frame(LOUD, 12)
  h.frame(QUIET, 25) // utterance ends -> thinking
  assert.equal(h.call.state, 'thinking')
  h.frame(LOUD, 45) // past the 500 ms onset grace
  assert.ok(h.json(h.sockets[0]).some(m => m.type === 'speech_probe'))
})

test('candidate retains audio, confirmed barge discards and suppresses stale replies', async () => {
  const h = harness()
  await h.start()
  msg(h, { type: 'tts', turn: 3, seq: 1 })
  msg(h, new ArrayBuffer(4))
  h.playing = true
  h.frame(LOUD, 45) // barge locally; server ack not yet seen
  const playedAfterBarge = h.played.length
  // In-flight audio stays buffered by the paused player until STT decides.
  msg(h, { type: 'tts', turn: 3, seq: 2 })
  msg(h, new ArrayBuffer(4))
  msg(h, { type: 'transcript', role: 'assistant', text: 'STALE', turn: 3 })
  assert.equal(h.played.length, playedAfterBarge + 1)
  msg(h, { type: 'barged', turn: 4 })
  assert.equal(h.stopAll, 1)
  // late arrivals from turns <= 4 stay suppressed
  msg(h, { type: 'tts', turn: 3, seq: 3 })
  msg(h, new ArrayBuffer(4))
  msg(h, { type: 'transcript', role: 'assistant', text: 'STALE2', turn: 4 })
  assert.equal(h.played.length, playedAfterBarge + 1)
  assert.ok(!h.events.some(e => e[0] === 'transcript' && e[2] === 'STALE2'))
  // the next turn's reply plays
  msg(h, { type: 'tts', turn: 5, seq: 4 })
  msg(h, new ArrayBuffer(4))
  msg(h, { type: 'transcript', role: 'assistant', text: 'fresh', turn: 5 })
  assert.equal(h.played.length, playedAfterBarge + 2)
  assert.ok(h.events.some(e => e[0] === 'transcript' && e[2] === 'fresh'))
})

test('empty/noise probe resumes only the matching candidate; End never resumes', async () => {
  const h = harness(); await h.start()
  h.playing = true; h.frame(LOUD, 45)
  const id = h.call.probeId
  msg(h, { type: 'speech_resume', probe_id: 'stale' })
  assert.equal(h.paused, true)
  msg(h, { type: 'speech_resume', probe_id: id, busy: false })
  assert.equal(h.paused, false)
  assert.equal(h.stopAll, 0)
  h.call.end()
  assert.equal(h.call.active, false)
})

test('an older confirmed interruption cannot unpause a newer candidate', async () => {
  const h = harness(); await h.start()
  h.call._bargeIn('old')
  h.call._bargeIn('new')
  msg(h, { type: 'barged', probe_id: 'old', turn: 3 })
  assert.equal(h.call.probeId, 'new')
  assert.equal(h.paused, true)
  msg(h, { type: 'speech_resume', probe_id: 'new', busy: false })
  assert.equal(h.paused, false)
})

test('drafts are distinct, stale/muted drafts ignored, choices single-use and removed on End', async () => {
  const h = harness(); await h.start()
  h.frame(LOUD, 12)
  msg(h, { type: 'transcript_draft', utt_id: 'old', text: 'wrong' })
  msg(h, { type: 'transcript_draft', utt_id: h.call.uttId, text: 'Actual draft' })
  assert.ok(h.events.some(e => e[0] === 'draft' && e[1] === 'Actual draft'))
  assert.ok(!h.events.some(e => e[1] === 'wrong'))
  h.call.setMuted(true)
  msg(h, { type: 'transcript_draft', utt_id: h.call.uttId, text: 'muted draft' })
  assert.ok(!h.events.some(e => e[1] === 'muted draft'))
  msg(h, { type: 'conversation_choices', turn: 3, choices: ['Yes', 'No'] })
  h.call.choose('Yes'); h.call.choose('No')
  assert.equal(h.json(h.sockets[0]).filter(m => m.type === 'conversation_choice').length, 1)
  msg(h, { type: 'choice_rejected', turn: 3 })
  assert.equal(h.paused, false)
  h.call.end()
  assert.equal(h.call.choiceTurn, null)
})

test('mute stops all mic audio and tells the server; unmute resumes monitoring', async () => {
  const h = harness()
  await h.start()
  h.call.setMuted(true)
  const n = h.sockets[0].sent.length
  h.frame(LOUD, 40)
  assert.equal(h.sockets[0].sent.length, n, 'no audio or markers while muted')
  assert.equal(h.json(h.sockets[0]).filter(m => m.type === 'mute').at(-1).muted, true)
  assert.equal(h.call.state, 'muted')
  h.call.setMuted(false)
  h.frame(QUIET, 30)
  h.frame(LOUD, 15)
  assert.ok(h.json(h.sockets[0]).some(m => m.type === 'utterance_start'))
})

test('messages from a closed call or a replaced socket are ignored', async () => {
  const h = harness()
  await h.start()
  const s = h.sockets[0]
  h.call.end()
  s.onmessage?.({ data: JSON.stringify({ type: 'transcript', role: 'assistant', text: 'ghost', turn: 9 }) })
  assert.ok(!h.events.some(e => e[2] === 'ghost'))
  assert.equal(h.json(s).at(-1).type, 'end', 'End call tells the server to detach (conversation preserved)')
})

test('approval prompts surface and answers go through the socket', async () => {
  const h = harness()
  await h.start()
  msg(h, { type: 'approval', request_id: 'r1', command: 'rm x', choices: ['once', 'deny'] })
  assert.ok(h.events.some(e => e[0] === 'approval' && e[1].request_id === 'r1'))
  h.call.respondApproval('r1', 'deny')
  assert.deepEqual(h.json(h.sockets[0]).at(-1), { type: 'approval', request_id: 'r1', choice: 'deny' })
})

test('server-initiated close (heartbeat timeout) ends the call and releases the mic', async () => {
  const h = harness()
  await h.start()
  msg(h, { type: 'closed', reason: 'heartbeat_timeout' })
  assert.equal(h.tracksStopped, 1)
  assert.ok(h.events.some(e => e[0] === 'ended' && e[1] === 'heartbeat_timeout'))
})

test('detector: constant speaker bleed during playback never trips, real speech does', () => {
  const d = new TurnDetector({ silenceMs: 400 })
  let t = 0
  for (let i = 0; i < 30; i++) d.update(0.01, (t += 20), false) // calibrate while quiet
  let tripped = false
  for (let i = 0; i < 100; i++) if (d.update(0.12, (t += 20), true)) tripped = true
  assert.equal(tripped, false)
  let ev
  for (let i = 0; i < 30 && !ev; i++) ev = d.update(0.6, (t += 20), true)
  assert.equal(ev.type, 'speech_start')
  assert.equal(ev.duringActive, true)
})

test('late finals never wipe an active English preview; background clears it', async () => {
  const h = harness(); await h.start(); h.frame(LOUD, 20)
  msg(h, {type:'transcript_draft', utt_id:h.call.uttId, text:'fresh words'})
  msg(h, {type:'transcript', role:'user', text:'previous words', turn:1, utt_id:'old'})
  assert.equal(h.events.filter(e=>e[0]==='draft').at(-1)[1], 'fresh words')
  h.call.foregroundLost()
  assert.deepEqual(h.events.filter(e=>e[0]==='draft').at(-1), ['draft','',''])
})

test('Quick mute stops capture, not a pending reply or playback', async () => {
  const h = harness()
  await h.call.start({ mode: 'quick', csrf: 'c' })
  h.sockets[0].onopen()
  msg(h, {type:'ready', session_id:'s1'})
  msg(h, {type:'state', state:'thinking', turn:1})
  h.call.setMuted(true)
  assert.equal(h.call.state, 'thinking')
  const sent = h.sockets[0].sent.length
  h.frame(LOUD, 30)
  assert.equal(h.sockets[0].sent.length, sent)
  h.playing = true
  h.call.playbackStarted()
  assert.equal(h.call.state, 'speaking')
  msg(h, {type:'tts_end', turn:1})
  h.playing = false
  h.call.playbackIdle()
  assert.equal(h.call.state, 'muted')
  // Interrupted audio may never send tts_end. A subsequent timeout must still settle.
  h.call.ttsEnded = false
  msg(h, {type:'barged', turn:1})
  msg(h, {type:'state', state:'thinking', turn:2})
  msg(h, {type:'state', state:'listening', turn:2})
  assert.equal(h.call.state, 'muted')
  h.call.setMuted(false)
  assert.equal(h.call.state, 'listening')
  h.call.end()
})
