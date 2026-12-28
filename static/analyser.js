// Read-only playback analysis shared by the sentence player (playback.js) and the Live PCM player (live.js).
// The analyser is a SIDE branch of each audio source, never connected to the output, so it cannot double the sound.
// `read()` returns the real amplitude of what is being played ({level 0..1, pcm Float32Array}) or null: nothing is simulated.

export function makeAnalyserTap(ctx) {
  let analyser = null
  let samples = null
  if (ctx && ctx.createAnalyser) {
    analyser = ctx.createAnalyser()
    analyser.fftSize = 512
    samples = new Float32Array(analyser.fftSize)
  }
  return {
    connect(src) {
      if (analyser) src.connect(analyser)
    },
    read() {
      if (!analyser) return null
      analyser.getFloatTimeDomainData(samples)
      let sum = 0
      for (const v of samples) sum += v * v
      return { level: Math.min(1, Math.sqrt(sum / samples.length) * 128 / 42), pcm: samples }
    },
    dispose() {
      analyser?.disconnect()
      analyser = samples = null
    },
  }
}
