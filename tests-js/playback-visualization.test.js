import test from 'node:test'
import assert from 'node:assert/strict'
import { makePlayer } from '../static/playback.js'

test('playback analyser follows actual sources without a second audible route', async () => {
  const sources = [], pending = []
  let amplitude = .125, disconnected = false
  const analyser = { fftSize: 512, getFloatTimeDomainData(a) { a.fill(amplitude) }, disconnect() { disconnected = true } }
  const ctx = {
    state: 'running', destination: {}, createAnalyser: () => analyser,
    resume() {}, close() {},
    decodeAudioData() { return new Promise(resolve => pending.push(resolve)) },
    createBufferSource() {
      const s = { routes: [], connect(n) { this.routes.push(n) }, start() {}, stop() { this.stopped = true }, disconnect() { this.detached = true } }
      sources.push(s); return s
    },
  }
  const p = makePlayer({ createContext: () => ctx })
  assert.equal(p.readVisualization(), null)
  p.enqueue(new ArrayBuffer(1))
  assert.equal(p.readVisualization(), null)
  pending.shift()({}); await Promise.resolve()
  const frame = p.readVisualization()
  assert.equal(frame.pcm[0], .125)
  assert.equal(frame.level, .125 * 128 / 42)
  assert.deepEqual(sources[0].routes, [ctx.destination, analyser])
  assert.equal(analyser.connect, undefined)
  ctx.state = 'suspended'; assert.equal(p.readVisualization(), null)
  ctx.state = 'running'
  p.enqueue(new ArrayBuffer(1)); pending.shift()({}); await Promise.resolve()
  sources[0].onended()
  assert.equal(sources[0].detached, true)
  amplitude = .25
  assert.equal(p.readVisualization().pcm[0], .25)
  assert.equal(sources.length, 2)
  p.stopAll(); assert.equal(p.readVisualization(), null)
  assert.equal(sources[1].stopped, true)
  p.enqueue(new ArrayBuffer(1)); p.stopAll(); pending.shift()({}); await Promise.resolve()
  assert.equal(sources.length, 2)
  p.close(); assert.equal(disconnected, true)
  assert.equal(p.readVisualization(), null)
})
