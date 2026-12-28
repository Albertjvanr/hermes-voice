import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { makePlayer } from '../static/playback.js'
import { bindSpeed } from '../static/speed.js'

function control(saved, blocked = false) {
  const button = { setAttribute(k, v) { this[k] = v }, toggleAttribute(k, v) { this[k] = v } }
  const storage = {
    getItem() { if (blocked) throw Error(); return saved },
    setItem(key, value) { if (blocked) throw Error(); saved = value },
  }
  const changes = []
  const read = bindSpeed(button, rate => changes.push(rate), () => storage)
  return { button, read, changes, saved: () => saved }
}

test('speed button: safe default, accessible cycle, persistence and blocked storage', () => {
  const c = control('9')
  assert.equal(c.read(), 1)
  assert.deepEqual(c.changes, [])
  for (const value of [1.5, 2, 1]) {
    c.button.onclick()
    assert.equal(c.button.textContent, `${value}×`)
    assert.ok(c.button['aria-label'].includes(`Playback speed ${value}×`))
    assert.equal(c.button['data-fast'], value !== 1)
    assert.equal(control(c.saved()).read(), value)
  }
  assert.deepEqual(c.changes, [1.5, 2, 1])
  const blocked = control('2', true)
  assert.equal(blocked.read(), 1)
  blocked.button.onclick()
  assert.equal(blocked.read(), 1.5)
})

function fixture(rate) {
  const sources = [], pending = []
  const ctx = { currentTime: 0, destination: {},
    decodeAudioData: () => new Promise(resolve => pending.push(resolve)),
    createBufferSource() {
      const src = { playbackRate: { value: 1 }, connect() {}, disconnect() {},
        start(when, offset) { this.offset = offset; this.initial = this.playbackRate.value },
        stop() { this.stopped = true } }
      sources.push(src)
      return src
    },
  }
  let idle = 0, starts = 0
  const p = makePlayer({ createContext: () => ctx, onIdle: () => idle++, onStart: () => starts++, rate })
  const add = (text, more = false) => p.enqueue(new ArrayBuffer(4), { turn: 1, text, more })
  return { p, ctx, sources, pending, add, idle: () => idle, starts: () => starts }
}

test('live changes integrate source seconds, not wall time, over pauses and packet boundaries', async () => {
  const { p, ctx, sources, pending, add, idle, starts } = fixture(1.5)
  add('One.', true); add('One.'); add('Two.')
  for (const i of [2, 0, 1]) pending[i]({ duration: 8 })
  await Promise.resolve()
  assert.equal(sources[0].initial, 1.5)
  ctx.currentTime = 1; p.setRate(2)
  assert.equal(sources[0].playbackRate.value, 2)
  ctx.currentTime = 1.5; p.setRate(1)
  assert.equal(sources.length, 1)
  assert.equal(starts(), 1)
  assert.ok(p.hasSource() && !sources[0].stopped)
  ctx.currentTime = 2; p.pause()
  ctx.currentTime = 12; p.setRate(2)
  assert.equal(sources.length, 1)
  assert.equal(p.hasSource(), false)
  assert.deepEqual(p.heard(), { turn: 1, partial: 'One.', completed: '' })
  p.resume(); assert.equal(sources[1].offset, 3); assert.equal(sources[1].initial, 2)
  ctx.currentTime = 12.25; p.pause(); p.resume()
  assert.equal(sources[2].offset, 3.5)
  sources[2].onended()
  assert.equal(p.heard().completed, '')
  assert.equal(sources[3].initial, 2)
  sources[3].onended()
  assert.deepEqual(p.heard(), { turn: 1, partial: 'Two.', completed: 'One.' })
  assert.equal(idle(), 0)
  sources[4].onended(); assert.equal(idle(), 1)
  assert.equal(p.heard().completed, 'One. Two.')
  add('Two.'); pending[3]({ duration: 1 }); await Promise.resolve()
  assert.equal(sources[5].initial, 2)
  assert.equal(sources[5].offset, 0)
})

test('pending decode, interruption, stop and teardown cannot restart stale speech at a new rate', async () => {
  const { p, sources, pending, add } = fixture(99)
  add('A'); pending[0]({ duration: 1 }); await Promise.resolve()
  assert.equal(sources[0].initial, 1)
  p.setRate(1.5); p.setRate(NaN); assert.equal(sources[0].playbackRate.value, 1.5)
  add('B'); p.pause(); p.stopAll(); p.setRate(2); pending[1]({ duration: 1 }); await Promise.resolve()
  p.resume(); assert.equal(sources.length, 1); assert.ok(sources[0].stopped)
  add('C'); p.setRate(1.5); pending[2]({ duration: 2 }); await Promise.resolve()
  assert.equal(sources[1].initial, 1.5)
  p.close(); p.setRate(2); p.resume(); assert.ok(sources[1].stopped)
  assert.equal(sources.length, 2); assert.equal(p.isPlaying(), false)
})

test('interruption between streamed packets retains partial, not completed, speech', async () => {
  const { p, sources, pending, add } = fixture(2)
  add('In progress.', true); pending[0]({ duration: .6 }); await Promise.resolve()
  sources[0].onended(); p.pause()
  assert.deepEqual(p.heard(), { turn: 1, completed: '', partial: 'In progress.' })
  p.stopAll(); assert.deepEqual(p.heard(), { turn: null, completed: '', partial: '' })
})

test('mono pitch worklet keeps tone frequency, passes normal speed through and never emits a paused tail', () => {
  const script = readFileSync(new URL('../static/pitch-worklet.js', import.meta.url), 'utf8')
  for (const sampleRate of [44100, 48000]) {
    let processor
    runInNewContext(script, { sampleRate, AudioWorkletProcessor: class {},
      registerProcessor(name, Node) { processor = new Node() } })
    for (const rate of [1, 1.5, 2, 1]) {
      let crossings = 0, last = 0
      const blocks = Math.floor(sampleRate / 128)
      for (let b = 0; b < blocks; b++) {
        const input = Float32Array.from({ length: 128 }, (_, i) => Math.sin(2 * Math.PI * 180 * rate * (b * 128 + i) / sampleRate))
        const output = new Float32Array(128)
        processor.process([[input]], [[output]], { rate: [rate] })
        if (rate === 1) assert.deepEqual(output, input)
        for (const value of output) {
          if (last < 0 && value >= 0) crossings++
          last = value
        }
      }
      assert.ok(Math.abs(crossings - 180) < 4, `${sampleRate} Hz at ${rate}×: ${crossings}`)
      const quiet = new Float32Array(128)
      processor.process([[]], [[quiet]], { rate: [rate] })
      assert.ok(quiet.every(x => x === 0))
    }
  }
})
