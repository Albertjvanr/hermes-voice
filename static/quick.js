// Quick Call helpers. DOM-free so the races and copy are unit-tested in node.
//
// Quick Call is a SECOND way to start a call: always the real default (Hermes) agent, its own conversation, its own
// transcript. The server enforces all of that; the browser never sends an agent or conversation id for it.

export const QUICK_NAME = 'Hermes'
export const QUICK_LABEL = 'Quick Call · ' + QUICK_NAME

export function helloFor({ mode, csrf, profile, sessionId }) {
  if (mode === 'quick') return { type: 'hello', csrf, mode: 'quick' } // selectors are never sent
  return { type: 'hello', csrf, profile, session_id: sessionId || null }
}

/** Which call mode may run right now. Only the owner of the live token may release it. */
export class ModeGuard {
  constructor() {
    this.mode = null
    this.token = 0
    this.clearing = false
  }

  canStart(mode) {
    if (this.mode) return false // one call at a time, in either mode
    if (mode === 'quick' && this.clearing) return false // never start a quick call into a clear in progress
    return true
  }

  /** Returns a token for the new call, or null if it may not start. */
  claim(mode) {
    if (!this.canStart(mode)) return null
    this.mode = mode
    return ++this.token
  }

  /** True only while `token` is the live call: callbacks of a finished/replaced call use this to drop themselves. */
  isLive(token) {
    return this.mode !== null && token === this.token
  }

  release(token) {
    if (token !== this.token) return false // a stale call can never release its successor
    this.mode = null
    return true
  }

  beginClear() {
    if (this.clearing) return false
    this.clearing = true
    return true
  }

  endClear() {
    this.clearing = false
  }
}

/** One transcript per mode. Quick keeps its lines across End/Start; only Clear (or sign-out) removes them. */
export class Transcripts {
  constructor() {
    this.lines = { normal: [], quick: [], live: [] }
  }

  /** Live speech arrives as small deltas: extend the open line of the same speaker and segment, else start one. */
  merge(mode, role, delta, seg) {
    const arr = this.lines[mode]
    const last = arr[arr.length - 1]
    if (last && last.role === role && last.seg === seg) last.text += delta
    else arr.push({ role, text: delta, seg })
  }

  add(mode, role, text) {
    this.lines[mode].push({ role, text })
  }

  /** The user talked over the voice: the newest assistant line is marked once, and later deltas start a new line. */
  markInterrupted(mode) {
    const arr = this.lines[mode]
    for (let i = arr.length - 1; i >= 0; i--) {
      if (arr[i].role !== 'assistant') continue
      if (!arr[i].interrupted) {
        arr[i].interrupted = true
        arr[i].text += ' [interrupted]'
        arr[i].seg = null
      }
      return true
    }
    return false
  }

  clear(mode) {
    if (mode) this.lines[mode] = []
    else this.lines = { normal: [], quick: [], live: [] }
  }

  get(mode) {
    return this.lines[mode].slice()
  }
}

/** The small Clear control exists only while there is something Quick to clear: a live Quick call, a Quick transcript,
 *  or a server-side quick conversation. Never at a fresh sign-in with nothing quick. */
export function clearVisible({ mode, quickLines, hasConversation }) {
  return mode === 'quick' || quickLines > 0 || !!hasConversation
}

/** Opt-in Quick memory state for Settings. Anything but an exact known server state is Off. */
export function memoryLabel(state) {
  return state === 'on' ? 'On' : state === 'unavailable' ? 'Unavailable' : 'Off'
}

/** What follows "Quick Call · Hermes". "Read-only" only while memory is off; "No actions" only for the engine that
 *  cannot act. */
export function quickSuffix(talkOnly, state) {
  const memory = memoryLabel(state)
  if (memory === 'Off') return talkOnly ? 'Read-only' : ''
  return 'Memory ' + memory.toLowerCase() + (talkOnly ? ' · No actions' : '')
}

/** Safari-specific, site-specific help; shown only after the browser actually refused the microphone. */
export function micHelp(reason, detail, userAgent = '') {
  if (reason !== 'mic_denied') return ''
  if (detail === 'NotFoundError' || detail === 'OverconstrainedError') {
    return 'No microphone was found. Check that one is connected and not in use, then try again.'
  }
  if (detail === 'NotReadableError') {
    return 'The microphone is busy in another app. Close it there, then try again.'
  }
  if (/Safari/i.test(userAgent) && !/Chrome|Chromium|CriOS|FxiOS|Edg/i.test(userAgent)) {
    return 'Microphone access was denied. In Safari, open this site’s page menu (aA), choose Website Settings → Microphone → Allow, then tap Start call again. Safari controls whether this choice is remembered.'
  }
  return 'Microphone access was denied. Open this site’s permissions in your browser and allow Microphone, then tap Start call again. Your browser controls whether this choice is remembered.'
}

export const QUICK_ENDED_COPY = {
  quick_cleared: 'Quick Call was cleared. The next Quick Call starts fresh.',
  superseded: 'Quick Call was started elsewhere, so this one ended.',
}
