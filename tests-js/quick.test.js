// FIXTURE tests for Quick Call: fake streams/sockets/clock only. No browser, gateway or inference.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { CallController } from '../static/call.js'
import { ModeGuard, QUICK_ENDED_COPY, QUICK_LABEL, Transcripts, helloFor, micHelp } from '../static/quick.js'

function harness({ gum } = {}) {
  const h = { sockets: [], tracksStopped: 0, captures: [], events: [], gums: 0 }
  const stream = { getTracks: () => [{ stop: () => h.tracksStopped++ }] }
  const env = {
    getUserMedia: (...a) => { h.gums++; return (gum || (() => Promise.resolve(stream)))(...a) },
    makeCapture: (s, onFrame) => { const c = { onFrame, stop() { this.stopped = true } }; h.captures.push(c); return c },
    openSocket: () => {
      const s = { readyState: 1, sent: [], send(x) { this.sent.push(x) }, close() { this.readyState = 3 } }
      h.sockets.push(s)
      return s
    },
    player: { enqueue() {}, stopAll() {}, isPlaying: () => false, close() {} },
    now: () => 0,
    setInterval: () => 1,
    clearInterval() {},
  }
  const ui = {
    onAudio() {}, onState: s => h.events.push(['state', s]), onTranscript: (r, t) => h.events.push(['transcript', r, t]),
    onApproval() {}, onResolved() {}, onError: m => h.events.push(['error', m]), onEnded: (r, d) => h.events.push(['ended', r, d]),
  }
  h.make = () => new CallController(env, ui, { silenceMs: 400 })
  h.call = h.make()
  h.hello = i => JSON.parse(h.sockets[i].sent[0])
  return h
}

test('quick hello never carries an agent or conversation id, even if the caller supplies them', async () => {
  const h = harness()
  await h.call.start({ mode: 'quick', profile: 'alpha', sessionId: 'sess-b1', csrf: 'c' })
  h.sockets[0].onopen()
  assert.deepEqual(h.hello(0), { type: 'hello', csrf: 'c', mode: 'quick' })
})

test('normal hello is unchanged', async () => {
  const h = harness()
  await h.call.start({ profile: 'alpha', sessionId: 's1', csrf: 'c' })
  h.sockets[0].onopen()
  assert.deepEqual(h.hello(0), { type: 'hello', csrf: 'c', profile: 'alpha', session_id: 's1' })
  assert.deepEqual(helloFor({ csrf: 'c', profile: 'alpha' }), { type: 'hello', csrf: 'c', profile: 'alpha', session_id: null })
})

test('ready carries the mode label through to the UI state info', async () => {
  const h = harness()
  const seen = []
  h.call.ui.onState = (s, info) => seen.push([s, info])
  await h.call.start({ mode: 'quick', csrf: 'c' })
  h.sockets[0].onopen()
  h.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 'q1', mode: 'quick', label: QUICK_LABEL }) })
  assert.equal(h.call.active, true)
  assert.equal(QUICK_LABEL, 'Quick Call · Hermes')
  assert.ok(seen.some(([s]) => s === 'listening'))
})

test('quick closed reasons end the call with a specific reason, never resume', async () => {
  for (const reason of ['quick_cleared', 'superseded']) {
    const h = harness()
    await h.call.start({ mode: 'quick', csrf: 'c' })
    h.sockets[0].onopen()
    h.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 'q1' }) })
    h.sockets[0].onmessage({ data: JSON.stringify({ type: 'closed', reason }) })
    assert.deepEqual(h.events.filter(e => e[0] === 'ended').map(e => e[1]), [reason])
    assert.equal(h.call.active, false)
    assert.equal(h.tracksStopped, 1)
    assert.ok(QUICK_ENDED_COPY[reason])
    assert.equal(h.gums, 1) // nothing asked for the microphone again
  }
})

test('microphone help is Safari site-specific, only after a refusal, never blanket advice', () => {
  const denied = micHelp('mic_denied', 'NotAllowedError', 'Version/18.0 Safari/605.1.15')
  assert.match(denied, /this site/)
  assert.match(denied, /Website Settings/)
  assert.doesNotMatch(denied, /all websites|every site|all sites|Settings app|Privacy/i)
  assert.equal(micHelp('connection_lost', 'x'), '')
  assert.equal(micHelp('background'), '')
  assert.match(micHelp('mic_denied', 'NotFoundError'), /No microphone/)
  assert.match(micHelp('mic_denied', 'NotReadableError'), /busy/)
  assert.doesNotMatch(micHelp('mic_denied', 'NotAllowedError', 'Chrome/130 Safari/537.36'), /In Safari/)
  assert.match(micHelp('mic_denied', 'NotAllowedError'), /browser controls whether/)
})

test('the permission refusal reaches the UI as the error NAME so the right help is chosen', async () => {
  const err = Object.assign(new Error('Permission denied by system'), { name: 'NotAllowedError' })
  const h = harness({ gum: () => Promise.reject(err) })
  await h.call.start({ mode: 'quick', csrf: 'c' })
  assert.deepEqual(h.events.find(e => e[0] === 'ended'), ['ended', 'mic_denied', 'NotAllowedError'])
  assert.equal(h.sockets.length, 0)
})

test('hidden/blur/pagehide while the permission prompt is open: late grant is released, nothing opens', async () => {
  let grant
  const h = harness({ gum: () => new Promise(r => { grant = r }) })
  const started = h.call.start({ mode: 'quick', csrf: 'c' })
  h.call.foregroundLost()
  grant({ getTracks: () => [{ stop: () => h.tracksStopped++ }] })
  await started
  assert.equal(h.tracksStopped, 1)
  assert.equal(h.sockets.length, 0)
  assert.equal(h.captures.length, 0)
})

test('foreground loss during a quick call releases tracks and socket and never resumes', async () => {
  const h = harness()
  await h.call.start({ mode: 'quick', csrf: 'c' })
  h.sockets[0].onopen()
  h.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 'q1' }) })
  h.call.foregroundLost()
  assert.equal(h.tracksStopped, 1)
  assert.equal(h.captures[0].stopped, true)
  assert.equal(h.sockets[0].readyState, 3)
  assert.equal(h.gums, 1)
  await new Promise(r => setTimeout(r, 10))
  assert.equal(h.gums, 1)
})

test('End then Start quickly: the old controller can never touch the new call', async () => {
  const h = harness()
  await h.call.start({ mode: 'quick', csrf: 'c' })
  h.sockets[0].onopen()
  h.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 'q1' }) })
  const old = h.sockets[0]
  h.call.end()
  await h.call.start({ mode: 'quick', csrf: 'c' })
  h.sockets[1].onopen()
  h.sockets[1].onmessage({ data: JSON.stringify({ type: 'ready', session_id: 'q1' }) })
  const before = h.events.length
  old.onmessage?.({ data: JSON.stringify({ type: 'transcript', role: 'assistant', text: 'STALE', turn: 1 }) })
  old.onclose?.()
  assert.equal(h.events.length, before)
  assert.equal(h.call.active, true)
})

test('ModeGuard: one call at a time, in either direction; stale tokens cannot release', () => {
  const g = new ModeGuard()
  const a = g.claim('quick')
  assert.ok(a)
  assert.equal(g.claim('normal'), null)
  assert.equal(g.claim('quick'), null)
  assert.equal(g.release(a + 99), false) // not the owner
  assert.equal(g.mode, 'quick')
  assert.equal(g.release(a), true)
  const b = g.claim('normal')
  assert.ok(b > a)
  assert.equal(g.isLive(a), false) // the earlier call's callbacks drop themselves
  assert.equal(g.isLive(b), true)
  assert.equal(g.release(a), false)
  assert.equal(g.mode, 'normal')
})

test('ModeGuard: a clear in progress blocks Quick start only; the normal call is independent', () => {
  const g = new ModeGuard()
  assert.equal(g.beginClear(), true)
  assert.equal(g.beginClear(), false) // no double clear
  assert.equal(g.canStart('quick'), false)
  assert.equal(g.canStart('normal'), true)
  const n = g.claim('normal')
  assert.ok(n)
  g.endClear()
  assert.equal(g.canStart('quick'), false) // a normal call is live
  g.release(n)
  assert.equal(g.canStart('quick'), true)
})

test('transcripts are separate per mode; quick survives End/Start; Clear wipes only quick', () => {
  const t = new Transcripts()
  t.add('normal', 'user', 'agenda?')
  t.add('quick', 'user', 'what time is it')
  t.add('quick', 'assistant', 'noon')
  t.clear('normal') // a new normal Start empties normal only
  assert.deepEqual(t.get('quick').map(l => l.text), ['what time is it', 'noon'])
  assert.deepEqual(t.get('normal'), [])
  t.add('normal', 'user', 'again')
  t.clear('quick') // Quick Clear
  assert.deepEqual(t.get('quick'), [])
  assert.deepEqual(t.get('normal').map(l => l.text), ['again'])
  t.clear() // sign-out
  assert.deepEqual(t.get('normal'), [])
})

test('clear while the permission prompt is pending releases the late grant and opens no socket', async () => {
  let grant
  const h = harness({ gum: () => new Promise(r => { grant = r }) })
  const g = new ModeGuard()
  const tok = g.claim('quick')
  const started = h.call.start({ mode: 'quick', csrf: 'c' })
  g.beginClear()
  h.call.end() // what Clear does first, synchronously
  g.release(tok)
  grant({ getTracks: () => [{ stop: () => h.tracksStopped++ }] })
  await started
  assert.equal(h.tracksStopped, 1)
  assert.equal(h.sockets.length, 0)
  g.endClear()
  assert.equal(g.canStart('quick'), true)
})

test('refresh/render never asks for the microphone: only the Start/Quick click handlers reach getUserMedia', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  const callJs = readFileSync(new URL('../static/call.js', import.meta.url), 'utf8')
  assert.equal(app.split('\n').filter(l => /getUserMedia/.test(l)).length, 1) // only the env wrapper line
  assert.equal((callJs.match(/this\.env\.getUserMedia\(/g) || []).length, 1) // only inside start()
  // call.start( is invoked from exactly one function, startCall, which only the two click handlers call
  // plus startLive's call.start({ csrf }): it opens a socket only; live.js requests the microphone after the server's ready
  assert.equal((app.match(/\.start\(/g) || []).length, 2)
  assert.equal(app.split('\n').filter(l => /\.start\(/.test(l) && /csrf \}\)/.test(l)).length, 1)
  const boot = app.slice(app.indexOf('async function boot()'), app.indexOf('const loginForm'))
  assert.doesNotMatch(boot, /startCall|\.start\(|getUserMedia/)
  assert.match(app, /\$\('call'\)\.onclick[\s\S]*startCall\('normal'\)/)
  assert.match(app, /\$\('quickCall'\)\.onclick[\s\S]*startCall\('quick'\)/)
  assert.doesNotMatch(app, /visibilitychange[^\n]*startCall|pageshow|permissions\.query/)
})

test('markup: Quick Call is a real secondary control with a 44px target and no id/profile fields', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  const css = readFileSync(new URL('../static/app.css', import.meta.url), 'utf8')
  assert.match(html, /id="quickCall"/)
  assert.match(html, /id="quickClear"/)
  assert.match(html, /id="micHelp"[^>]*hidden/)
  assert.match(html, /id="call"/) // the main Start call is kept
  assert.match(css, /\.quick-btn\{[^}]*min-height:44px/)
  assert.match(css, /\.linkbtn\{[^}]*min-height:44px[^}]*min-width:44px/)
})

test('Quick Call is not gated by any availability/refusal layer in the browser', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  const q = readFileSync(new URL('../static/quick.js', import.meta.url), 'utf8')
  assert.doesNotMatch(app + q, /quickAvail|mayStartQuick|quickAvailability|loadQuickAvailability|QUICK_FALLBACK_UNAVAILABLE/)
  assert.doesNotMatch(html, /id="quickCall"[^>]*\bdisabled\b/) // enabled in the static markup
  assert.doesNotMatch(html, /quickNote|unavailable right now/)
  const nonLive = app.split('\n').filter(l => !/live/i.test(l)).join('\n') // the separate, opt-in Live trial has its own status
  assert.doesNotMatch(nonLive, /quickAvailable|available/i) // the only /api/quick read is the has_conversation boolean
  assert.match(html, /id="quickClear"[^>]*>Clear</) // small contextual Clear stays
  assert.match(html, /id="quickClear"[^>]*\bhidden\b/) // hidden until there is something Quick to clear
  assert.match(html, /Quick Call <small>· Hermes<\/small>/) // approved label
})

test('startCall: only the guard decides; Quick sends no selectors and never a conversation id', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  const fn = app.slice(app.indexOf('async function startCall'))
  assert.ok(fn.indexOf('guard.claim') > -1)
  assert.match(fn, /mode === 'quick' \? \{ mode, csrf \}/)
  assert.doesNotMatch(app, /ignore_rules/)
})

test('guard: Quick cannot start while normal is live, into a Clear, or twice; normal is independent of Clear', () => {
  const g = new ModeGuard()
  assert.equal(g.canStart('quick'), true)
  g.beginClear()
  assert.equal(g.canStart('quick'), false)
  assert.equal(g.canStart('normal'), true)
  g.endClear()
  const t = g.claim('quick')
  assert.equal(g.claim('quick'), null)
  assert.equal(g.claim('normal'), null)
  g.release(t)
  assert.notEqual(g.claim('normal'), null)
  assert.equal(g.canStart('quick'), false)
})

test('Quick and normal hello messages: quick never carries selectors even if supplied', () => {
  assert.deepEqual(helloFor({ mode: 'quick', csrf: 'c', profile: 'alpha', sessionId: 'sess-a1' }), { type: 'hello', csrf: 'c', mode: 'quick' })
  assert.deepEqual(helloFor({ mode: 'normal', csrf: 'c', profile: 'alpha', sessionId: 's' }), { type: 'hello', csrf: 'c', profile: 'alpha', session_id: 's' })
})

test('call.js/quick.js carry no memory-safety claim for Quick Call', () => {
  for (const f of ['call.js', 'quick.js', 'app.js']) {
    const src = readFileSync(new URL('../static/' + f, import.meta.url), 'utf8')
    assert.doesNotMatch(src, /never saves|no long-term memory|memory_writes_blocked/i, f)
  }
})

test('Clear is shown only for a live Quick call, a Quick transcript or an existing quick conversation', async () => {
  const { clearVisible } = await import('../static/quick.js')
  assert.equal(clearVisible({ mode: null, quickLines: 0, hasConversation: false }), false) // fresh sign-in
  assert.equal(clearVisible({ mode: 'normal', quickLines: 0, hasConversation: false }), false)
  assert.equal(clearVisible({ mode: 'quick', quickLines: 0, hasConversation: false }), true)
  assert.equal(clearVisible({ mode: null, quickLines: 2, hasConversation: false }), true)
  assert.equal(clearVisible({ mode: null, quickLines: 0, hasConversation: true }), true)
})

test('Clear visibility is driven by syncControls and never touches the normal selection', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.match(app, /\$\('quickClear'\)\.hidden = !clearVisible\(/)
  assert.doesNotMatch(app, /\$\('quickClear'\)\.hidden = false/)
  const clear = app.slice(app.indexOf("$('quickClear').onclick"), app.indexOf("$('mute').onclick"))
  assert.doesNotMatch(clear, /topics\.|\$\('agent'\)|\$\('topic'\)|transcripts\.clear\('normal'\)|transcripts\.clear\(\)/)
})
