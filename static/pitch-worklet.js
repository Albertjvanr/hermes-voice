// Mono speech: undo the pitch rise from AudioBufferSourceNode.playbackRate.
// Read short grains at the reciprocal rate, skipping ahead at waveform matches.
// No lookahead or queued output: the source still owns stop, timing and ended.
class VoicePitch extends AudioWorkletProcessor {
  static get parameterDescriptors() {
    return [{ name: 'rate', defaultValue: 1, minValue: 1, maxValue: 2, automationRate: 'k-rate' }]
  }

  constructor() {
    super()
    this.lag = Math.round(sampleRate * .014)
    this.search = Math.round(sampleRate * .010)
    this.fade = Math.round(sampleRate * .004)
    this.samples = new Float32Array(this.lag * 3)
    this.pos = 0
    this.rate = 1
  }

  // Compare a few milliseconds of recent waveform; prefer nearby low-error joins.
  match(now, from) {
    const data = this.samples, size = data.length
    let best = Infinity, start = now
    for (let pos = now; pos >= now - this.search; pos -= 2) {
      let error = 0
      for (let k = 1; k <= this.fade; k += 6) {
        const delta = data[(from - k) % size] - data[(pos - k) % size]
        error += delta * delta
        if (error >= best) break
      }
      if (error < best) { best = error; start = pos }
    }
    return start
  }

  sample(pos) {
    const i = Math.floor(pos), mix = pos - i, data = this.samples
    return data[i % data.length] * (1 - mix) + data[(i + 1) % data.length] * mix
  }

  process(inputs, outputs, params) {
    const input = inputs[0][0], output = outputs[0][0], rate = params.rate[0]
    if (!input || rate === 1) {
      if (input) output.set(input)
      this.rate = 1
      return true
    }
    if (rate !== this.rate) {
      this.rate = rate
      this.cursor = this.pos
      this.left = 0
    }
    for (let i = 0; i < input.length; i++, this.pos++) {
      this.samples[this.pos % this.samples.length] = input[i]
      if (this.pos - this.cursor >= this.lag) {
        this.previous = this.cursor
        this.cursor = this.match(this.pos, Math.round(this.cursor))
        this.left = this.fade
      }
      let value = this.sample(this.cursor)
      if (this.left > 0) {
        value += (this.sample(this.previous) - value) * this.left-- / this.fade
        this.previous += 1 / rate
      }
      output[i] = value
      this.cursor += 1 / rate
    }
    return true
  }
}
registerProcessor('hermes-voice-pitch', VoicePitch)
