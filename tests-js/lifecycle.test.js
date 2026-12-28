// FIXTURE tests for review items 5-10 (restart state, startup failures, ready gating, iOS priming,
// decode ordering, agent-switch races). Fake streams/contexts/sockets only: no browser, gateway or inference.
import test from 'node:test'
import assert from 'node:assert/strict'

import { CallController } from '../static/call.js'
import { makePlayer } from '../static/playback.js'
import { makeCaptureFactory } from '../static/capture.js'
import { NEW_TOPIC, TopicModel } from '../static/topics.js'

const FRAME_MS = 20
const QUIET = 0.01
const LOUD = 0.5

function harness({ gum, makeCapture, prepare = true } = {}) {
  const h = { t: 0, sockets: [], tracksStopped: 0, captures: [], events: [], played: [], stopAll: 0, calls: [] }
  const stream = { getTracks: () => [{ stop: () => h.tracksStopped++ }] }
  const env = {
    getUserMedia: gum || (() => Promise.resolve(stream)),
    makeCapture: makeCapture || ((s, onFrame) => {
      const c = { onFrame, stopped: false, stop() { this.stopped = true } }
      h.captures.push(c)
      return c
    }),
    openSocket: () => {
      const s = { readyState: 1, sent: [], send(x) { this.sent.push(x) }, close() { this.readyState = 3 } }
      h.sockets.push(s)
      return s
    },
    player: {
      pause() {}, resume() {},
      enqueue: (buf, meta) => h.played.push({ buf, meta }),
      stopAll: () => { h.stopAll++ },
      isPlaying: () => false,
      close: () => {},
    },
    now: () => h.t,
    setInterval: () => 1,
    clearInterval: () => {},
  }
  if (prepare) {
    env.prepareAudio = () => h.calls.push('prepare')
    env.releaseAudio = () => h.calls.push('release')
  }
  const ui = {
    onState: (s, info) => h.events.push(['state', s, info]),
    onTranscript: (r, t) => h.events.push(['transcript', r, t]),
    onApproval() {}, onResolved() {}, onError: m => h.events.push(['error', m]),
    onEnded: r => h.events.push(['ended', r]),
  }
  h.call = new CallController(env, ui, { silenceMs: 400 })
  h.stream = stream
  h.last = () => h.sockets.at(-1)
  h.frame = (level, n = 1) => {
    for (let i = 0; i < n; i++) {
      h.t += FRAME_MS
      h.captures.at(-1).onFrame(level, new Int16Array([Math.round(level * 1000), h.t % 30000]))
    }
  }
  h.json = s => s.sent.filter(x => typeof x === 'string').map(x => JSON.parse(x))
  h.msg = o => h.last().onmessage({ data: typeof o === 'string' || o instanceof ArrayBuffer ? o : JSON.stringify(o) })
  h.begin = async () => { // start + open, but NOT ready
    await h.call.start({ profile: 'alpha', sessionId: null, csrf: 'c' })
    h.last().onopen()
  }
  h.ready = (sid = 's1') => {
    h.msg({ type: 'ready', session_id: sid })
    h.frame(QUIET, 30)
  }
  return h
}

// ---- item 5: restart after barge-in --------------------------------------------------------------------------
test('restart after a barge-in: old minTurn/pendingMeta/ttsEnded/uttSeq never leak into the next call', async () => {
  const h = harness()
  await h.begin()
  h.ready()
  h.frame(LOUD, 12)
  h.frame(QUIET, 25) // utterance 1 -> thinking
  h.frame(LOUD, 45) // barge while thinking
  h.msg({ type: 'barged', turn: 9 }) // server turn counter had reached 9
  h.msg({ type: 'tts', turn: 10, seq: 1 }) // metadata for audio that will never arrive (call ends first)
  assert.equal(h.call.minTurn, 9)
  h.call.end()
  assert.equal(h.call.active, false)

  await h.begin() // second call on a fresh socket: server turn numbers restart at 0
  assert.equal(h.call.minTurn, 0)
  assert.equal(h.call.pendingMeta, null)
  assert.equal(h.call.ttsEnded, true)
  assert.equal(h.call.uttSeq, 0)
  assert.equal(h.call.barging, false)
  h.ready('s2')
  h.msg(new ArrayBuffer(4)) // stray binary with no metadata: not played
  assert.equal(h.played.length, 0)
  h.msg({ type: 'tts', turn: 1, seq: 1 })
  h.msg(new ArrayBuffer(4))
  assert.equal(h.played.length, 1, 'fresh turn 1 audio is not dropped by the old call minTurn=9')
  h.frame(LOUD, 12)
  assert.equal(h.json(h.last()).find(m => m.type === 'utterance_start').utt_id, 'u1')
})

// ---- item 7: startup failures + ready gating -----------------------------------------------------------------
test('makeCapture throwing after the mic was acquired releases the stream, socket and prepared audio', async () => {
  const h = harness({ makeCapture: () => { throw new Error('no audio') } })
  await h.call.start({ profile: 'alpha', csrf: 'c' })
  assert.equal(h.tracksStopped, 1)
  assert.equal(h.call.active, false)
  assert.equal(h.last().readyState, 3)
  assert.deepEqual(h.events.filter(e => e[0] === 'ended'), [['ended', 'start_failed']])
  assert.ok(h.calls.includes('release'))
})

test('capture pipeline failing asynchronously (worklet load / resume) releases the mic', async () => {
  let rej
  const cap = { ready: new Promise((_, r) => (rej = r)), stopped: false, stop() { this.stopped = true } }
  const h = harness({ makeCapture: () => cap })
  await h.begin()
  rej(new Error('addModule failed'))
  await new Promise(r => setImmediate(r))
  assert.equal(cap.stopped, true)
  assert.equal(h.tracksStopped, 1)
  assert.deepEqual(h.events.filter(e => e[0] === 'ended'), [['ended', 'capture_failed']])
})

test('speech before the backend is ready is neither sent nor buffered (no hello protocol error)', async () => {
  const h = harness()
  await h.begin()
  h.frame(QUIET, 30)
  h.frame(LOUD, 20) // user starts talking while the gateway is still opening
  assert.deepEqual(h.json(h.last()).map(m => m.type), ['hello'])
  assert.equal(h.last().sent.length, 1, 'no audio frames either')
  h.msg({ type: 'ready', session_id: 's1' })
  h.frame(QUIET, 30)
  h.frame(LOUD, 12)
  assert.ok(h.json(h.last()).some(m => m.type === 'utterance_start'))
})

test('audio is prepared synchronously inside start() (the click), before getUserMedia resolves', () => {
  let resolve
  const h = harness({ gum: () => new Promise(r => (resolve = r)) })
  const p = h.call.start({ profile: 'alpha', csrf: 'c' }) // not awaited: only the synchronous part has run
  assert.deepEqual(h.calls, ['prepare'])
  h.call.foregroundLost()
  resolve(h.stream)
  return p.then(() => {
    assert.equal(h.tracksStopped, 1)
    assert.ok(h.calls.includes('release'))
  })
})

// ---- item 9: playback priming + decode ordering -------------------------------------------------------------
function fakeAudio() {
  const log = { ctxs: [], decodes: [], started: [], sources: [], resumes: 0, closed: 0 }
  const createContext = () => {
    const ctx = {
      destination: {},
      resume() { log.resumes++; return Promise.resolve() },
      close() { log.closed++; return Promise.resolve() },
      createBuffer: () => ({ silent: true }),
      createBufferSource: () => {
        const s = { connect() {}, start() { log.started.push(s.buffer) }, stop() {}, onended: null }
        log.sources.push(s)
        return s
      },
      decodeAudioData: buf => new Promise((res, rej) => log.decodes.push({ buf, res, rej })),
    }
    log.ctxs.push(ctx)
    return ctx
  }
  return { log, createContext }
}

test('prime() creates, resumes and unlocks the context synchronously (iOS user-gesture rule)', () => {
  const a = fakeAudio()
  const p = makePlayer({ createContext: a.createContext })
  p.prime()
  assert.equal(a.log.ctxs.length, 1)
  assert.equal(a.log.resumes, 1)
  assert.deepEqual(a.log.started, [{ silent: true }])
  p.enqueue(new ArrayBuffer(2)) // later async TTS reuses the primed context
  assert.equal(a.log.ctxs.length, 1)
})

test('sentences play in arrival order even when decodes resolve out of order', async () => {
  const a = fakeAudio()
  const idle = []
  const p = makePlayer({ createContext: a.createContext, onIdle: () => idle.push(1) })
  p.prime()
  a.log.started.length = 0
  p.enqueue(new ArrayBuffer(1)) // S1
  p.enqueue(new ArrayBuffer(1)) // S2
  p.enqueue(new ArrayBuffer(1)) // S3
  assert.equal(p.isPlaying(), true)
  a.log.decodes[2].res('S3')
  a.log.decodes[1].res('S2')
  await Promise.resolve(); await Promise.resolve()
  assert.deepEqual(a.log.started, [], 'S2/S3 wait for S1')
  a.log.decodes[0].res('S1')
  await Promise.resolve(); await Promise.resolve()
  assert.deepEqual(a.log.started, ['S1'])
})

test('a played sentence is followed by the next in order; a failed decode never blocks the queue', async () => {
  const a = fakeAudio()
  let idle = 0
  const p = makePlayer({ createContext: a.createContext, onIdle: () => idle++ })
  p.prime()
  a.log.started.length = 0
  p.enqueue(new ArrayBuffer(1))
  p.enqueue(new ArrayBuffer(1))
  p.enqueue(new ArrayBuffer(1))
  a.log.decodes[1].rej(new Error('bad mp3'))
  a.log.decodes[2].res('S3')
  a.log.decodes[0].res('S1')
  await new Promise(r => setImmediate(r))
  assert.deepEqual(a.log.started, ['S1'])
  assert.equal(idle, 0)
  a.log.sources.at(-1).onended() // S1 finished -> failed S2 skipped -> S3
  assert.deepEqual(a.log.started, ['S1', 'S3'])
  a.log.sources.at(-1).onended()
  assert.equal(idle, 1, 'idle only after the whole queue drained')
})

test('stopAll drops a decode that finishes after a barge-in; close is final and idempotent', async () => {
  const a = fakeAudio()
  const p = makePlayer({ createContext: a.createContext })
  p.prime()
  a.log.started.length = 0
  p.enqueue(new ArrayBuffer(1))
  p.stopAll()
  assert.equal(p.isPlaying(), false)
  a.log.decodes[0].res('LATE')
  await Promise.resolve(); await Promise.resolve()
  assert.deepEqual(a.log.started, [])
  p.close()
  p.close()
  assert.equal(a.log.closed, 1)
  p.enqueue(new ArrayBuffer(1))
  p.prime()
  assert.equal(a.log.ctxs.length, 1, 'a closed player never creates another context')
})

// ---- item 9: capture context ---------------------------------------------------------------------------------
function fakeCaptureEnv({ failModule = false } = {}) {
  const log = { ctxs: 0, resumed: 0, closed: 0, modules: [], nodes: 0 }
  const createContext = () => {
    log.ctxs++
    return {
      resume: () => { log.resumed++; return Promise.resolve() },
      close: () => { log.closed++; return Promise.resolve() },
      audioWorklet: { addModule: url => { log.modules.push(url); return failModule ? Promise.reject(new Error('boom')) : Promise.resolve() } },
      createMediaStreamSource: () => ({ connect() {} }),
    }
  }
  const createNode = () => { log.nodes++; return { port: {} } }
  return { log, factory: makeCaptureFactory({ createContext, createNode, workletUrl: '/w.js' }) }
}

test('capture: prepare() in the gesture is reused, explicitly resumed, and addModule failure rejects ready', async () => {
  const c = fakeCaptureEnv({ failModule: true })
  c.factory.prepare()
  assert.equal(c.log.ctxs, 1)
  assert.equal(c.log.resumed, 1)
  const cap = c.factory.makeCapture({}, () => {})
  assert.equal(c.log.ctxs, 1, 'prepared context reused')
  await assert.rejects(cap.ready, /boom/)
  assert.equal(c.log.resumed, 2, 'explicit resume before addModule')
  cap.stop()
  assert.equal(c.log.closed, 1)
})

test('capture: a prepared context that is never used is closed by release()', () => {
  const c = fakeCaptureEnv()
  c.factory.prepare()
  c.factory.release()
  c.factory.release()
  assert.equal(c.log.closed, 1)
})

// ---- item 8: agent-switch stale list + selected new conversation ------------------------------------------------
function topicHarness() {
  const h = { renders: [], busy: [], errors: [], pending: {} }
  h.model = new TopicModel({
    fetchSessions: profile => new Promise((res, rej) => (h.pending[profile] = { res, rej })),
    render: r => h.renders.push(JSON.parse(JSON.stringify(r))),
    busy: b => h.busy.push(b),
    error: m => h.errors.push(m),
  })
  return h
}

test('rapid agent switch: a stale slow response never fills the other agent\'s topic list', async () => {
  const h = topicHarness()
  const a = h.model.load('alpha')
  const b = h.model.load('beta')
  h.pending.beta.res([{ id: 'b1', title: 'Beta chat' }])
  await b
  h.pending.alpha.res([{ id: 'a1', title: 'Alpha chat' }]) // arrives late
  await a
  const last = h.renders.at(-1)
  assert.equal(last.profile, 'beta')
  assert.deepEqual(last.topics.map(t => t.id), ['b1'])
  assert.equal(h.busy.at(-1), false)
  // switching cleared the list immediately, before any response
  assert.deepEqual(h.renders[0], { profile: 'alpha', topics: [], selected: NEW_TOPIC })
  assert.deepEqual(h.renders[1], { profile: 'beta', topics: [], selected: NEW_TOPIC })
})

test('a failed latest load re-enables Start and an old failure is ignored', async () => {
  const h = topicHarness()
  const a = h.model.load('alpha')
  const b = h.model.load('beta')
  h.pending.alpha.rej(new Error('old'))
  await a
  assert.deepEqual(h.errors, [])
  h.pending.beta.rej(new Error('net'))
  await b
  assert.equal(h.errors.length, 1)
  assert.equal(h.busy.at(-1), false)
})

test('the real session id from ready is inserted and selected; End then Start resumes it, not a new topic', async () => {
  const h = topicHarness()
  const p = h.model.load('alpha')
  h.pending.alpha.res([{ id: 'a1', title: 'Alpha chat' }])
  await p
  h.model.adopt('alpha', 'real-new-id')
  const last = h.renders.at(-1)
  assert.equal(last.selected, 'real-new-id')
  assert.deepEqual(last.topics.map(t => t.id), ['real-new-id', 'a1'])
  h.model.adopt('alpha', 'real-new-id') // idempotent
  assert.equal(h.renders.at(-1).topics.length, 2)
})

test('adopt for an agent the user has since left is ignored (no cross-profile selection)', async () => {
  const h = topicHarness()
  const a = h.model.load('alpha')
  h.pending.alpha.res([])
  await a
  const b = h.model.load('beta')
  h.pending.beta.res([])
  await b
  const n = h.renders.length
  h.model.adopt('alpha', 'alpha-session')
  assert.equal(h.renders.length, n)
  assert.equal(h.model.selected, NEW_TOPIC)
})

test('invalidate (sign-out) drops an in-flight list and re-enables Start', async () => {
  const h = topicHarness()
  const a = h.model.load('alpha')
  h.model.invalidate()
  h.pending.alpha.res([{ id: 'a1', title: 'x' }])
  await a
  assert.equal(h.renders.at(-1).topics.length, 0)
  assert.equal(h.busy.at(-1), false)
})

// ---- item 6 (client side): server-closed reasons end the call -------------------------------------------------
test('server closed{signed_out} ends the call and releases everything', async () => {
  const h = harness()
  await h.begin()
  h.ready()
  h.msg({ type: 'closed', reason: 'signed_out' })
  assert.equal(h.call.active, false)
  assert.equal(h.tracksStopped, 1)
  assert.deepEqual(h.events.filter(e => e[0] === 'ended'), [['ended', 'signed_out']])
})
