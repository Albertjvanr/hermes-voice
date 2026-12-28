// Turn detector: speech onset, natural end-of-turn on silence, and phase-aware barge-in.
//
// Adapted from Hermes Agent desktop `apps/desktop/src/lib/voice-barge-in.ts` (full-duplex VAD monitor),
// constants and trigger shape preserved:
//  - the noise floor is calibrated from QUIET samples only and HELD while the agent is thinking/speaking,
//    so speaker bleed never raises the floor and makes the trigger unreachable;
//  - while the agent is active the trigger is clamped up (bleed alone can't trip it) and capped (speech
//    always stays reachable);
//  - a short grace window after playback onset suppresses the start transient;
//  - detection is a windowed majority (>= 80% of the window above trigger).
// Levels use the same byte-domain scale as `voice-level-processor.ts` (RMS / 42, 0..1).

export const CALIBRATION_MS = 400
export const SUSTAINED_MS_ACTIVE = 300 // while the agent talks/thinks: a deliberate interruption
export const SUSTAINED_MS_IDLE = 160 // while it is the user's turn: quick onset
export const SUSTAINED_MAJORITY = 0.8
export const MIN_TRIGGER_LEVEL = 0.075
export const FLOOR_MULTIPLIER = 3.5
export const PLAYBACK_MIN_TRIGGER_LEVEL = 0.14
export const TRIGGER_CEILING_LEVEL = 0.37
export const PLAYBACK_GRACE_MS = 500
export const PLAYBACK_GAP_FOR_GRACE_MS = 1000
export const FLOOR_SAMPLE_CAP = 200
export const UTTERANCE_MAX_MS = 30000
export const DEFAULT_SILENCE_MS = 1100
export const PRE_ROLL_MS = 900 // audio kept before the trigger so the first syllables survive

export class TurnDetector {
  constructor({ silenceMs = DEFAULT_SILENCE_MS, sustainActiveMs = SUSTAINED_MS_ACTIVE } = {}) {
    this.silenceMs = silenceMs
    this.sustainActiveMs = sustainActiveMs
    this.reset()
  }

  reset() {
    this.floorSamples = []
    this.quietFloor = 0
    this.floorLocked = false
    this.calibratedSince = null
    this.recent = []
    this.speaking = false
    this.speechStartedAt = 0
    this.quietSince = null
    this.wasActive = false
    this.activeSeen = false
    this.lastActiveAt = 0
    this.graceUntil = 0
  }

  /** Back to waiting for speech (keeps the calibrated floor). */
  endTurn() {
    this.speaking = false
    this.quietSince = null
    this.recent = []
  }

  _pushFloor(level) {
    this.floorSamples.push(level)
    if (this.floorSamples.length > FLOOR_SAMPLE_CAP) this.floorSamples.shift()
    const sorted = [...this.floorSamples].sort((a, b) => a - b)
    this.quietFloor = sorted[sorted.length >> 1] ?? 0
  }

  /**
   * @param {number} level 0..1 mic level
   * @param {number} now ms clock
   * @param {boolean} active the agent is thinking or its audio is playing
   * @returns {null | {type: 'speech_start', duringActive: boolean} | {type: 'speech_end', reason: string}}
   */
  update(level, now, active) {
    if (this.speaking) {
      if (level >= MIN_TRIGGER_LEVEL) this.quietSince = null
      else this.quietSince ??= now
      if (this.quietSince !== null && now - this.quietSince >= this.silenceMs) return this._end('silence')
      if (now - this.speechStartedAt >= UTTERANCE_MAX_MS) return this._end('max_length')
      return null
    }

    if (!this.floorLocked) {
      if (!active) {
        this.calibratedSince ??= now
        this._pushFloor(level)
      }
      if (active || (this.calibratedSince !== null && now - this.calibratedSince >= CALIBRATION_MS)) {
        this.floorLocked = true
      }
    }

    if (active && !this.wasActive) {
      if (!this.activeSeen || now - this.lastActiveAt >= PLAYBACK_GAP_FOR_GRACE_MS) {
        this.graceUntil = now + PLAYBACK_GRACE_MS
      }
      this.activeSeen = true
    }
    this.wasActive = active
    if (active) this.lastActiveAt = now

    let trigger = Math.max(MIN_TRIGGER_LEVEL, this.quietFloor * FLOOR_MULTIPLIER)
    if (active) trigger = Math.min(Math.max(trigger, PLAYBACK_MIN_TRIGGER_LEVEL), TRIGGER_CEILING_LEVEL)
    if (this.floorLocked && !active && level < trigger) this._pushFloor(level) // track ambient drift

    const sustained = active ? this.sustainActiveMs : SUSTAINED_MS_IDLE
    const above = this.floorLocked && level >= trigger && now >= this.graceUntil
    this.recent.push({ above, at: now })
    while (this.recent.length && now - this.recent[0].at > sustained) this.recent.shift()
    const count = this.recent.reduce((n, s) => n + (s.above ? 1 : 0), 0)
    const span = this.recent.length ? now - this.recent[0].at : 0

    if (above && span >= sustained * SUSTAINED_MAJORITY && count >= this.recent.length * SUSTAINED_MAJORITY) {
      this.speaking = true
      this.speechStartedAt = now
      this.quietSince = null
      this.recent = []
      return { type: 'speech_start', duringActive: active }
    }
    return null
  }

  _end(reason) {
    this.endTurn()
    return { type: 'speech_end', reason }
  }
}

/** Fixed-duration ring of recent PCM frames so an utterance keeps its first syllables (pre-roll). */
export class PreRoll {
  constructor(maxMs = PRE_ROLL_MS) {
    this.maxMs = maxMs
    this.frames = []
  }

  push(pcm, now) {
    this.frames.push({ pcm, at: now })
    while (this.frames.length && now - this.frames[0].at > this.maxMs) this.frames.shift()
  }

  drain() {
    const out = this.frames.map(f => f.pcm)
    this.frames = []
    return out
  }

  clear() {
    this.frames = []
  }
}
