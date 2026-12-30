import { activityPanel } from './activity.js?v=public-1'
import { lineEl } from './transcript.js?v=public-1'
import { taskPanel } from './tasks.js?v=public-1'
// UI wiring: sign-in, agent/topic selection, orb, transcript, approvals, browser-backed CallController env.
import { CallController } from './call.js?v=public-1'
import { makePlayer } from './playback.js?v=public-2'
import { bindSpeed } from './speed.js?v=public-2'
import { makeCaptureFactory } from './capture.js?v=public-1'
import { NEW_TOPIC, TopicModel } from './topics.js'
import { VoiceOrb } from './orb.js'
import { createLoginController, SETUP_NOTICE } from './auth.js'
import { LIVE_ENDED_COPY, LiveController, engineLabel, liveButtonState, liveStatusText, makePcmPlayer } from './live.js'
import { ModeGuard, QUICK_ENDED_COPY, QUICK_LABEL, Transcripts, clearVisible, memoryLabel, micHelp, quickSuffix } from './quick.js'

const $ = id => document.getElementById(id)
const app = $('app')
let csrf = null
let call = null
let player = null
const playbackSpeed = bindSpeed($('speed'), rate => player?.setRate?.(rate))
const guard = new ModeGuard() // which call mode is live (one at a time) and whether a Quick clear is running
let talkOnly = false
let quickMemory = 'off' // server-side state word only
let quickHasConversation = false // server-side: a quick conversation exists (never its id)
const transcripts = new Transcripts() // normal and Quick transcripts are separate
let liveStatus = null // server readiness for the GPT-Live trial (never credentials)
let liveClearing = false
let shownMode = 'normal'
let topicsBusy = false
let taskFeed = false, away = document.hidden
const jobs = taskPanel($, (profile, signal) => api(`/api/profiles/${encodeURIComponent(profile)}/tasks`, { signal }))
function syncJobs() {
  const profile = guard.mode === 'quick' ? 'default' : $('agent').value
  jobs.select(csrf && taskFeed && !away && guard.mode !== 'live' && profile ? profile : null)
}

// ---- orb (from the accepted prototype) --------------------------------------------------------
const N = 72
const R0 = 66
const svgNS = 'http://www.w3.org/2000/svg'
const bars = []
for (let i = 0; i < N; i++) {
  const l = document.createElementNS(svgNS, 'line')
  l.setAttribute('class', 'bar')
  $('bars').appendChild(l)
  bars.push(l)
}
const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches
let mode = 'ready'
const orb = new VoiceOrb(N)
function draw(t) {
  const output = call?.active && player?.readVisualization()
  if (output) orb.playback.push(output.level, output.pcm, t)
  else orb.playback.reset()
  const levels = orb.step(t)
  for (let i = 0; i < N; i++) {
    const a = (i / N) * Math.PI * 2 - Math.PI / 2
    const r2 = R0 + 4 + (0.1 + (reduce ? 0 : levels[i]) * 0.75) * 30
    const c = Math.cos(a)
    const s = Math.sin(a)
    const b = bars[i]
    b.setAttribute('x1', 100 + c * R0)
    b.setAttribute('y1', 100 + s * R0)
    b.setAttribute('x2', 100 + c * r2)
    b.setAttribute('y2', 100 + s * r2)
  }
  $('coreDot').style.transform = `scale(${1 + (reduce ? 0 : Math.max(...levels)) * 0.05})`
  $('halo').style.opacity = mode === 'ready' || mode === 'muted' ? 0.35 : 0.6
}
function loop(t) {
  draw(t)
  requestAnimationFrame(loop)
}
if (reduce) draw(0)
else requestAnimationFrame(loop)

const COPY = {
  ready: ['Ready to talk', 'Choose an agent and topic, then start the call.'],
  connecting: ['Connecting…', 'Allow the microphone if asked.'],
  listening: ['Listening', 'Speak any time, including over Hermes.'],
  reconnecting: ['Reconnecting…','Microphone paused'],
  thinking: ['Thinking', 'Hermes is working on it. You can interrupt.'],
  speaking: ['Speaking', 'Talk to interrupt.'],
  muted: ['Muted', 'Hermes cannot hear you.'],
  error: ['Call ended', ''],
}
function setMode(m, sub) {
  mode = m
  if (!['listening', 'thinking', 'speaking', 'muted'].includes(m)) orb.reset()
  app.dataset.state = m
  $('label').textContent = COPY[m][0]
  const p = $('sub')
  p.textContent = sub ?? COPY[m][1]
  p.className = m === 'error' ? 'err' : ''
  if (reduce) draw(0)
}

// ---- API helpers --------------------------------------------------------------------------------
async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) }
  if (opts.method && opts.method !== 'GET') {
    headers['Content-Type'] = 'application/json'
    if (csrf) headers['X-CSRF-Token'] = csrf
  }
  const res = await fetch(path, { credentials: 'same-origin', ...opts, headers })
  const body = await res.json().catch(() => ({}))
  if (!res.ok) {
    // The sign-in expired or was revoked (e.g. signed out elsewhere): drop to the login screen, end any call.
    if (res.status === 401 && !opts.signal?.aborted && path !== '/api/login' && csrf !== null) authLost('Your sign-in expired. Please sign in again.')
    throw Object.assign(new Error(body.error || `HTTP ${res.status}`), { status: res.status })
  }
  return body
}

// Any change of identity (sign-in, sign-out, expiry) bumps this; async work started under an older one is dropped.
let authGen = 0
function authLost(message) {
  authGen++
  csrf = null
  call && call.active && call.end()
  topics.invalidate()
  transcripts.clear()
  quickHasConversation = false
  liveStatus = null
  renderTranscript()
  syncControls()
  $('approval').open && $('approval').close()
  showLogin(false)
  $('loginErr').textContent = message || ''
}

function showLogin(setupRequired) {
  taskFeed = false
  syncJobs()
  show('login')
  $('setupNotice').hidden = !setupRequired
  $('setupNotice').textContent = setupRequired ? SETUP_NOTICE : ''
  $('loginForm').hidden = setupRequired
  $('recheck').hidden = !setupRequired
}

function show(view) {
  $('login').hidden = view !== 'login'
  $('call-view').hidden = view !== 'call'
  $('signout').hidden = view !== 'call'
  $('settingsButton').hidden = view !== 'call' || guard.mode !== null
  if (view !== 'call') {
    $('voiceSettings').close()
    $('liveSection').open = false
    $('liveStatus').textContent = ''
  }
  if (view === 'login') app.dataset.state = 'signedout'
}

async function boot() {
  const gen = authGen
  try {
    const s = await api('/api/session')
    if (gen !== authGen) return // the user signed in/out while this was in flight
    if (!s.authenticated) return showLogin(!!s.setup_required)
    csrf = s.csrf
    show('call')
    setMode('ready')
    loadQuickState()
    loadLiveState()
    await loadProfiles()
  } catch (e) {
    showLogin(false)
    $('loginErr').textContent = 'Cannot reach the server: ' + e.message
  }
}

const loginForm = createLoginController({
  api,
  ui: {
    values: () => ({ username: $('username').value, password: $('password').value, remember: $('remember').checked }),
    error: m => { $('loginErr').textContent = m },
    busy: b => { $('signin').disabled = b },
    clearPassword: () => { $('password').value = '' },
  },
  async onSuccess(r) {
    authGen++
    csrf = r.csrf
    show('call')
    setMode('ready')
    loadQuickState()
    loadLiveState()
    await loadProfiles()
  },
})
$('loginForm').addEventListener('submit', e => { e.preventDefault(); loginForm.submit() })
$('recheck').onclick = () => boot()
$('signout').onclick = async () => {
  // Order matters: end the call (releases mic/audio/socket) BEFORE the request, then invalidate the identity so
  // nothing started under the old sign-in can touch the UI afterwards. The server also closes our socket.
  const csrfNow = csrf
  authGen++
  call && call.active && call.end()
  topics.invalidate()
  transcripts.clear()
  quickHasConversation = false
  liveStatus = null
  renderTranscript()
  csrf = null
  showLogin(false)
  try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfNow || '' }, body: '{}' }) } catch {}
}

// Diagnostics are opt-in. Opening Settings never starts a call or retries a provider.
$('settingsButton').onclick = () => {
  if (!csrf || guard.mode !== null) return
  $('liveSection').open = false
  loadQuickState() // memory can become On or stop working after a call; this only reads its state
  $('voiceSettings').showModal()
}
$('settingsDone').onclick = () => $('voiceSettings').close()

async function loadLiveState() {
  const gen = authGen
  try {
    const r = await api('/api/live')
    if (gen !== authGen) return
    liveStatus = r
  } catch {
    if (gen !== authGen) return
    liveStatus = { available: false, enabled_flag: false, message: 'Live trial status unavailable.', detail: null }
  }
  syncControls()
}

// Whether a quick conversation already exists (a boolean only). Decides if the small Clear control is shown.
async function loadQuickState() {
  const gen = authGen
  try {
    const r = await api('/api/quick')
    if (gen !== authGen) return
    talkOnly = r.talk_only === true
    quickHasConversation = !!r.has_conversation
    quickMemory = r.memory
  } catch {} // keep the last known state (sign-out resets it): a failed refresh must not hide Clear
  syncControls()
}

// ---- agents + topics (real data only) ----------------------------------------------------------------
const topics = new TopicModel({
  fetchSessions: async profile => (await api(`/api/profiles/${encodeURIComponent(profile)}/sessions`)).sessions,
  render({ topics: list, selected }) {
    const sel = $('topic')
    sel.replaceChildren(new Option('New topic', NEW_TOPIC), ...list.map(t => new Option(t.label, t.id)))
    sel.value = selected
  },
  busy(b) { topicsBusy = b; syncControls() }, // never Start against a half-loaded list
  error: m => toast(m),
})
async function loadProfiles() {
  const gen = authGen
  const sel = $('agent')
  sel.innerHTML = ''
  try {
    const { profiles, task_feed } = await api('/api/profiles')
    if (gen !== authGen) return
    taskFeed = task_feed === true // don't poll an older server while waiting for activation
    for (const p of profiles) sel.add(new Option(p.label || p.name, p.name))
    if (!profiles.length) return toast('No agents found.')
    await topics.load(sel.value)
  } catch (e) {
    toast('Could not load agents: ' + e.message)
  }
}
$('agent').onchange = () => {
  transcripts.clear('normal') // never keep another agent's transcript on screen (Quick Call's is separate)
  renderTranscript()
  topics.load($('agent').value)
}
$('topic').onchange = () => {
  topics.select($('topic').value)
  transcripts.clear('normal')
  renderTranscript()
}

function toast(msg) { $('toast').textContent = msg || '' }

// ---- transcript -----------------------------------------------------------------------------------
$('tx').onclick = () => {
  const t = $('transcript')
  t.hidden = !t.hidden
  $('tx').setAttribute('aria-pressed', String(!t.hidden))
  $('tx').textContent = t.hidden ? 'Show transcript' : 'Hide transcript'
  if (!t.hidden) {
    showLatestLine()
    $('draftText').scrollTop = $('draftText').scrollHeight
  }
}
function showLatestLine() {
  const t = $('transcript')
  const last = t.lastElementChild
  // Open long answers at their beginning, without scrolling the whole phone page.
  if (last?.classList.contains('reply')) t.scrollTop = last.offsetTop - 8
  else t.scrollTop = t.scrollHeight
}
function renderTranscript() {
  $('transcript').replaceChildren(...transcripts.get(shownMode).map(l => lineEl(shownMode, l.role, l.text)))
  showLatestLine()
}
function addLiveDelta(role, delta, seg) {
  transcripts.merge('live', role, delta, seg)
  if (shownMode !== 'live') return
  renderTranscript()
}
function addLine(mode, role, text) {
  transcripts.add(mode, role, text)
  if (mode === 'quick') syncControls()
  if (mode !== shownMode) return
  $('transcript').appendChild(lineEl(mode, role, text))
  showLatestLine()
}

// ---- approvals --------------------------------------------------------------------------------------
const LABEL = { once: 'Approve once', session: 'Approve for session', always: 'Always approve', deny: 'Deny' }
function showApproval(req) {
  $('apDesc').textContent = req.description || 'Hermes wants to run a command.'
  $('apCmd').textContent = req.command || ''
  const row = $('apRow')
  row.replaceChildren()
  for (const c of req.choices) {
    const b = document.createElement('button')
    b.className = c === 'deny' ? 'secondary' : 'secondary approve'
    b.textContent = LABEL[c] || c
    b.onclick = () => {
      call && call.respondApproval(req.request_id, c)
      $('approval').close()
    }
    row.appendChild(b)
  }
  $('approval').showModal()
}

// ---- playback (Web Audio, sentence queue, instantly cancellable) ---------------------------------------
// The player lives in playback.js (arrival-ordered decode queue, iOS priming); it is created per call in newCall().

// ---- call ---------------------------------------------------------------------------------------------
const capture = makeCaptureFactory({
  createContext: () => new AudioContext(),
  createNode: ctx => new AudioWorkletNode(ctx, 'hermes-voice-capture', { numberOfOutputs: 0 }),
  workletUrl: '/static/capture-worklet.js',
})
const env = {
  recover:true,
  hidden:()=>document.hidden,
  abandon({csrf,...binding}) {
    fetch('/api/voice/end',{method:'POST',credentials:'same-origin',keepalive:true,
      headers:{'X-CSRF-Token':csrf,'Content-Type':'application/json'},body:JSON.stringify(binding)}).catch(()=>{})
  },
  getUserMedia: c => navigator.mediaDevices.getUserMedia(c),
  // Called synchronously from the Start click (user gesture): unlock playback and create the capture context.
  prepareAudio() {
    player && player.prime()
    capture.prepare()
  },
  releaseAudio: () => capture.release(),
  makeCapture: (stream, onFrame) => capture.makeCapture(stream, onFrame),
  openSocket() {
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/voice`)
    ws.binaryType = 'arraybuffer'
    return ws
  },
  get player() { return player },
  now: () => performance.now(),
  setInterval: (f, ms) => setInterval(f, ms),
  clearInterval: id => clearInterval(id),
}

// One place decides every control from the guard: nothing else toggles Start/Quick/Mute/selectors.
function syncControls() {
  const active = guard.mode
  syncJobs()
  if (active === 'normal' || active === 'quick') app.dataset.captionCall = active
  else delete app.dataset.captionCall
  app.dataset.mode = active || 'normal'
  $('call').textContent = active === 'normal' ? 'End call' : 'Start call'
  $('call').setAttribute('aria-pressed', String(active === 'normal'))
  $('call').disabled = active === 'quick' || active === 'live' || (active === null && topicsBusy)
  const suffix = quickSuffix(talkOnly, quickMemory)
  $('quickText').replaceChildren(...(active === 'quick' ? ['End Quick Call'] : ['Quick Call ', Object.assign(document.createElement('small'), { textContent: '· ' + (suffix || 'Hermes') })]))
  $('quickCall').setAttribute('aria-pressed', String(active === 'quick'))
  $('quickCall').disabled = active === 'normal' || active === 'live' || (active === null && !guard.canStart('quick'))
  const lb = liveButtonState(liveStatus, active, liveClearing)
  const inLive = active === 'live'
  $('settingsButton').hidden = $('call-view').hidden || active !== null
  if (active !== null && $('voiceSettings').open) $('voiceSettings').close()
  $('trialState').textContent = !liveStatus ? 'Checking…' : liveStatus.available ? 'Available' : liveStatus.state === 'disabled' ? 'Off' : 'Unavailable'
  $('liveSection').hidden = !liveStatus
  $('memoryState').textContent = memoryLabel(quickMemory)
  // Only an active Live call needs its End and Clear buttons on the call screen.
  const dock = $(inLive ? 'activeTrial' : 'trialDock')
  if ($('trialControls').parentNode !== dock) dock.append($('trialControls'))
  $('activeTrial').hidden = !inLive
  $('liveCall').hidden = !inLive && !liveStatus?.available
  $('liveCall').disabled = lb.disabled
  $('liveText').textContent = lb.text
  $('liveCall').setAttribute('aria-pressed', String(active === 'live'))
  $('liveStatus').textContent = active === 'live' ? '' : liveStatusText(liveStatus)
  $('liveClear').hidden = !(active === 'live' || transcripts.get('live').length || (liveStatus && liveStatus.has_conversation))
  $('trialControls').hidden = $('liveCall').hidden && $('liveClear').hidden
  $('liveClear').disabled = liveClearing
  $('engineTag').textContent = talkOnly && (active || shownMode) === 'quick' ? 'Live lookups · No actions' : engineLabel(active || shownMode)
  $('quickClear').hidden = !clearVisible({ mode: active, quickLines: transcripts.get('quick').length, hasConversation: quickHasConversation })
  $('quickClear').disabled = guard.clearing
  $('modeTag').hidden = !active
  $('modeTag').textContent = active === 'live' ? 'Live trial · Hermes' : active === 'normal' ? `Full Call · ${$('agent').selectedOptions[0]?.textContent || 'Hermes'}` : ['Quick Call · Hermes', suffix].filter(Boolean).join(' · ')
  $('mute').disabled = active === null || !!call?.recovery
  if (active === null) {
    $('mute').setAttribute('aria-pressed', 'false')
    $('mute').textContent = 'Mute'
  }
  $('agent').disabled = $('topic').disabled = active !== null
  $('selectors').classList.toggle('dim', active === 'quick' || active === 'live')
}

const ENDED_COPY = {
  background: 'Call ended because the app left the foreground. Tap Start call to talk again.',
  heartbeat_timeout: 'Call ended: the connection went quiet.',
  resume_failed: 'Could not restore the call. Check the conversation before repeating a request.',
  resume_timeout: 'Couldn’t reconnect in 30 seconds. Check the conversation before repeating your request.',
  call_limit: 'Another call is still open. Close it before trying again.',
  connection_lost: 'Connection lost. Tap Start call to retry.',
  mic_denied: 'Microphone access is required to talk.',
  backend_closed: 'The Hermes session closed.',
  capture_failed: 'Could not start the microphone pipeline. Tap Start call to retry.',
  start_failed: 'Could not start the call. Tap Start call to retry.',
  shared_conversation_conflict: 'Another Hermes surface is using this conversation, so the call was ended. Pick another topic or try again when it is idle.',
}

function newCall(mode, token) {
  player && player.close()
  player = makePlayer({
    createContext: () => new AudioContext(),
    rate: playbackSpeed(),
    onIdle: () => live() && me.playbackIdle(),
    onStart: () => live() && me.playbackStarted(),
  })
  const panel = activityPanel($)
  function checkAudio() {
    if (live() && !me.recovery) $('resumeAudio').hidden = !(player.suspended() || me.capture?.suspended?.())
  }
  const callProfile = $('agent').value
  // `live()` is false once this call ended, was replaced, or lost the guard: its late callbacks then change nothing.
  const live = () => call === me && guard.isLive(token)
  const me = new CallController(env, {
    onState: (s, info) => {
      if (!live() || s === 'ended') return
      // The ready message carries the REAL conversation id of a normal call. Insert and select it so End then Start
      // resumes that conversation. Quick Call never adopts anything: its conversation is not a topic.
      if (mode === 'normal' && info && info.sessionId) topics.adopt(callProfile, info.sessionId)
      if (mode === 'quick' && s !== 'connecting') { quickHasConversation = true; syncControls() }
      setMode(s)
      // Memory can stop working mid-call. Only asked when it is configured.
      if (mode === 'quick' && s === 'listening' && memoryLabel(quickMemory) !== 'Off') loadQuickState()
      if (s==='reconnecting' || s==='connecting') $('resumeAudio').hidden=true
      if (s==='reconnecting' || s==='listening' && !info?.resumed) toast('')
      panel.state(s,info)
      $('mute').disabled = s==='reconnecting'
      if (s==='connecting') $('steps').hidden=true
    },
    onActivity: (code,turn,missed) => { if(live()) panel.show(code,turn,missed) },
    onCountdown: secs => { if(live()) panel.countdown(secs) },
    onRecovered: msg => {
      if (!live()) return
      panel.recovered(msg)
      $('resumeAudio').onclick=()=>{
        if (!live() || me.recovery) return
        player.prime(); me.capture?.resume?.(); setTimeout(checkAudio,300)
      }
      setTimeout(checkAudio,350)
      if (msg.missed_audio && $('transcript').hidden) $('tx').click()
    },
    onAudio: frame => {
      if (!live()) return
      if (frame) orb.mic.push(frame.level, frame.pcm, frame.now)
      else orb.mic.reset()
    },
    onTranscript: (role, text) => live() && addLine(mode, role, text),
    onDraft: (text, status) => {
      if (!live()) return
      if (text !== null) $('draftText').textContent = text
      $('draftStatus').textContent = status
      $('draft').hidden = !status
      if (status) $('draftText').scrollTop = $('draftText').scrollHeight
    },
    onChoices: choices => {
      if (!live()) return
      $('conversationChoices').replaceChildren(...choices.map(text => {
        const b = document.createElement('button')
        b.className = 'secondary'
        b.textContent = text
        b.onclick = () => me.choose(text)
        return b
      }))
      $('conversationChoices').hidden = !choices.length
    },
    onApproval: req => live() && showApproval(req),
    onResolved: () => live() && $('approval').open && $('approval').close(),
    onError: m => live() && toast(m),
    onEnded: (reason, detail) => {
      const wasLive = live()
      guard.release(token) // only the owning call can release; a stale one is a no-op
      if (!wasLive) return
      panel.end()
      if (mode === 'quick' && memoryLabel(quickMemory) !== 'Off') loadQuickState()
      $('resumeAudio').hidden=true; $('resumeAudio').onclick=null
      if (['resume_failed','resume_timeout'].includes(reason)) toast('')
      orb.reset()
      draw(performance.now())
      syncControls()
      $('approval').open && $('approval').close()
      const help = micHelp(reason, detail, navigator.userAgent)
      $('micHelp').textContent = help
      $('micHelp').hidden = !help
      if (reason === 'ended') return setMode('ready')
      if (reason === 'quick_cleared') return setMode('ready', QUICK_ENDED_COPY.quick_cleared)
      if (reason === 'signed_out' || reason === 'auth_expired') return authLost('Your sign-in ended. Please sign in again.')
      setMode('error', QUICK_ENDED_COPY[reason] || ENDED_COPY[reason] || `Call ended (${reason}).`)
      if (['resume_failed','resume_timeout'].includes(reason)) {
        if (mode==='quick') $('quickText').textContent='Restart Quick Call'
        else $('call').textContent='Restart call'
      }
      $('label').textContent = ['connection_lost','resume_failed','resume_timeout'].includes(reason) ? 'Connection lost' : 'Call ended'
    },
  })
  call = me
}

// Only the two click handlers below ever reach this (and so ever ask for the microphone): never boot, render,
// refresh, focus or visibility changes.
async function startCall(mode) {
  // The guard refuses a second call (or a Quick start into a Clear) before the microphone or any socket is touched.
  const token = guard.claim(mode)
  if (token === null) return
  toast('')
  $('micHelp').hidden = true
  shownMode = mode
  // Both modes retain their own transcript across End/Start; changing a normal selector clears only normal.
  newCall(mode, token)
  $('transcript').hidden = false
  $('tx').setAttribute('aria-pressed', 'true')
  $('tx').textContent = 'Hide transcript'
  syncControls()
  renderTranscript()
  const me = call
  try {
    // The start call runs its audio priming synchronously, before its first await: still inside this click.
    // Quick sends no agent and no conversation id: the server decides both.
    const topic = $('topic').value
    const args = mode === 'quick' ? { mode, csrf } : { mode, profile: $('agent').value, sessionId: topic === NEW_TOPIC ? null : topic, csrf }
    await me.start(args)
  } catch (e) {
    toast('Could not start the call: ' + (e && e.message))
    me.active && me.end()
  }
}
$('call').onclick = () => (guard.mode === 'normal' ? call.end() : startCall('normal'))
$('quickCall').onclick = () => (guard.mode === 'quick' ? call.end() : startCall('quick'))
$('quickClear').onclick = async () => {
  if (!guard.beginClear()) return
  if (guard.mode === 'quick') call.end() // synchronous: microphone, audio and socket are released before anything else
  transcripts.clear('quick')
  if (shownMode === 'quick') renderTranscript()
  syncControls()
  try {
    await api('/api/quick/clear', { method: 'POST', body: '{}' })
    quickHasConversation = false
    toast('Quick Call cleared. The next Quick Call starts fresh.')
  } catch (e) {
    toast('Could not clear Quick Call: ' + (e && e.message))
  } finally {
    guard.endClear()
    syncControls()
  }
}
// ---- GPT-Live trial (QUICK only, disabled unless the server reports it available) ------------------------------
function newLiveCall(token) {
  player && player.close()
  player = makePcmPlayer({ createContext: () => new AudioContext(), onIdle: () => call && call.playbackIdle() })
  const live = () => call === me && guard.isLive(token)
  const me = new LiveController(env, {
    onState: s => {
      if (!live() || s === 'ended') return
      setMode(s)
    },
    onAudio: frame => {
      if (!live()) return
      if (frame) orb.mic.push(frame.level, frame.pcm, performance.now())
      else orb.mic.reset()
    },
    onLiveTranscript: (role, delta, seg) => live() && addLiveDelta(role, delta, seg),
    onInterrupted: () => {
      if (!live()) return
      transcripts.markInterrupted('live')
      if (shownMode === 'live') renderTranscript()
    },
    onApproval: req => live() && showApproval(req),
    onResolved: () => live() && $('approval').open && $('approval').close(),
    onError: m => live() && toast(m),
    onEnded: (reason, detail) => {
      const wasLive = live()
      guard.release(token)
      if (!wasLive) return
      orb.reset()
      draw(performance.now())
      syncControls()
      $('approval').open && $('approval').close()
      loadLiveState() // availability may have changed (credits, quota); the status line says so honestly
      const help = micHelp(reason, detail, navigator.userAgent)
      $('micHelp').textContent = help
      $('micHelp').hidden = !help
      if (reason === 'ended') return setMode('ready')
      if (reason === 'signed_out' || reason === 'auth_expired') return authLost('Your sign-in ended. Please sign in again.')
      setMode('error', LIVE_ENDED_COPY[reason] || ENDED_COPY[reason] || `Call ended (${reason}).`)
      $('label').textContent = reason === 'live_unavailable' ? 'Live unavailable' : 'Call ended'
    },
  })
  call = me
}

function startLive() {
  // The button is only enabled when the server reported Live available, and the server re-checks everything.
  if (!(liveStatus && liveStatus.available) || liveClearing) return
  const token = guard.claim('live')
  if (token === null) return
  toast('')
  $('micHelp').hidden = true
  shownMode = 'live'
  renderTranscript()
  newLiveCall(token)
  $('transcript').hidden = false
  $('tx').setAttribute('aria-pressed', 'true')
  $('tx').textContent = 'Hide transcript'
  syncControls()
  try {
    call.start({ csrf }) // opens the socket only; the microphone is requested after the server says Live really started
  } catch (e) {
    toast('Could not start Live: ' + (e && e.message))
    call.active && call.end()
  }
}
$('liveCall').onclick = () => (guard.mode === 'live' ? call.end() : startLive())
$('liveClear').onclick = async () => {
  if (liveClearing) return
  liveClearing = true
  if (guard.mode === 'live') call.end()
  transcripts.clear('live')
  if (shownMode === 'live') renderTranscript()
  syncControls()
  try {
    await api('/api/live/clear', { method: 'POST', body: '{}' })
    toast('Live trial cleared. The next Live call starts fresh.')
  } catch (e) {
    toast('Could not clear Live: ' + (e && e.message))
  } finally {
    liveClearing = false
    await loadLiveState()
  }
}
$('mute').onclick = () => {
  if (!call || !call.active || guard.mode === null) return
  const muted = !call.muted
  call.setMuted(muted)
  $('mute').setAttribute('aria-pressed', String(muted))
  $('mute').textContent = muted ? 'Unmute' : 'Mute'
}

// Foreground only: any loss of visibility/focus releases mic, audio and socket. Never auto-resume.
const lose = () => {
  away = true
  if (call?.active) call.foregroundLost()
  syncJobs()
}
// Only the authenticated task view returns; capture still requires an explicit gesture.
function restoreJobs() {
  away = document.hidden
  syncJobs()
}
document.addEventListener('visibilitychange', () => document.hidden ? lose() : restoreJobs())
addEventListener('focus', restoreJobs)
addEventListener('pagehide', lose)
// Fail closed even while connecting or waiting for permission. A prompt-induced blur may require an explicit retry.
addEventListener('blur', lose)
addEventListener('freeze', lose)

boot()