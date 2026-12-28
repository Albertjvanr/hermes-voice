// AudioWorklet: mic level + 16 kHz mono PCM16 frames (~20 ms) for the call.
// Level computation is adapted from Hermes Agent desktop `apps/desktop/src/lib/voice-level-processor.ts`
// (same byte-domain scale, RMS / 42, so the VAD thresholds ported from voice-barge-in.ts stay valid).
const TARGET_RATE = 16000
const WINDOW = 256
const FRAME = 320 // samples @16 kHz = 20 ms

class VoiceCapture extends AudioWorkletProcessor {
  constructor() {
    super()
    this.win = new Float32Array(WINDOW)
    this.cursor = 0
    this.step = sampleRate / TARGET_RATE
    this.pos = 0
    this.out = new Int16Array(FRAME)
    this.n = 0
  }

  level() {
    let sum = 0
    for (const v of this.win) {
      const centered = Math.max(0, Math.min(255, Math.floor(128 * (v + 1)))) - 128
      sum += centered * centered
    }
    return Math.min(1, Math.sqrt(sum / WINDOW) / 42)
  }

  process(inputs) {
    const input = inputs[0] && inputs[0][0]
    if (!input) return true
    for (let i = 0; i < input.length; i++) {
      this.win[this.cursor] = input[i]
      this.cursor = (this.cursor + 1) % WINDOW
      this.pos += 1
      if (this.pos >= this.step) {
        this.pos -= this.step
        const s = Math.max(-1, Math.min(1, input[i]))
        this.out[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff
        if (this.n === FRAME) {
          const pcm = this.out.slice()
          this.port.postMessage({ level: this.level(), pcm }, [pcm.buffer])
          this.n = 0
        }
      }
    }
    return true // output stays silent: the microphone is never routed to the speakers
  }
}

registerProcessor('hermes-voice-capture', VoiceCapture)
