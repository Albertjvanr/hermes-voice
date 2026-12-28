// Audio-only radial envelope: no clock-driven waves. PCM is already captured for the call.
export class MicOrb {
  constructor(count = 72) {
    this.target = new Float32Array(count)
    this.values = new Float32Array(count)
    this.reset()
  }
  reset() {
    this.target.fill(0)
    this.values.fill(0)
    this.lastFrame = -Infinity
    this.lastDraw = null
  }
  push(level, pcm, now) {
    this.lastFrame = now
    const gain = Number.isFinite(level) ? Math.min(1, Math.max(0, (level - 0.025) / 0.65)) : 0
    const samples = pcm instanceof Float32Array ? pcm : new Int16Array(pcm)
    const scale = pcm instanceof Float32Array ? 1 : 32768
    for (let i = 0; i < this.target.length; i++) {
      const start = Math.floor(i * samples.length / this.target.length)
      const end = Math.max(start + 1, Math.floor((i + 1) * samples.length / this.target.length))
      let sum = 0
      for (let j = start; j < end; j++) sum += ((samples[j] || 0) / scale) ** 2
      const local = Math.min(1, Math.sqrt(sum / (end - start)) * 4)
      this.target[i] = gain * (0.35 + 0.65 * local)
    }
  }
  step(now) {
    const dt = this.lastDraw === null ? 20 : Math.max(0, Math.min(100, now - this.lastDraw))
    this.lastDraw = now
    if (now - this.lastFrame > 120) this.target.fill(0)
    for (let i = 0; i < this.values.length; i++) {
      const target = this.target[i]
      const tau = target > this.values[i] ? 55 : 160
      this.values[i] += (target - this.values[i]) * (1 - Math.exp(-dt / tau))
      if (this.values[i] < 0.0005 && target === 0) this.values[i] = 0
    }
    return this.values
  }
}

// Maximum envelopes show either voice without doubling amplitude. Barge-in stops playback upstream.
export class VoiceOrb {
  constructor(count = 72) { this.mic = new MicOrb(count); this.playback = new MicOrb(count) }
  reset() { this.mic.reset(); this.playback.reset() }
  step(now) {
    const mic = this.mic.step(now), playback = this.playback.step(now)
    return mic.map((v, i) => Math.max(v, playback[i]))
  }
}
