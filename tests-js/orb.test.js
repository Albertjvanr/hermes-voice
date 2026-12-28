import test from 'node:test'
import assert from 'node:assert/strict'
import { MicOrb, VoiceOrb } from '../static/orb.js'

const pcm = value => new Int16Array(320).fill(value).buffer

test('silence is stationary; louder captured audio makes larger edges', () => {
  const orb = new MicOrb(72)
  assert.ok(orb.step(0).every(v => v === 0))
  orb.push(0.01, pcm(20), 0)
  assert.ok(orb.step(20).every(v => v === 0))
  orb.push(0.15, pcm(1500), 20)
  const quiet = orb.step(40)[0]
  orb.push(0.7, pcm(8000), 40)
  assert.ok(orb.step(60)[0] > quiet)
})

test('shape comes from PCM, is bounded, and settles after silence or missing frames', () => {
  const orb = new MicOrb(72)
  const frame = new Int16Array(320)
  frame.fill(10000, 160)
  orb.push(0.7, frame.buffer, 0)
  const values = orb.step(60)
  assert.ok(values[60] > values[10])
  assert.ok(values.every(v => v >= 0 && v <= 1))
  for (let t = 80; t < 2000; t += 20) orb.step(t)
  assert.ok(orb.step(2000).every(v => v === 0))
  orb.push(1, pcm(32767), 2020)
  orb.step(2040)
  orb.reset()
  assert.ok(orb.step(2060).every(v => v === 0))
})


test('mic mute leaves playback visible, interruption selects mic, End resets both', () => {
  const orb = new VoiceOrb(72)
  orb.mic.push(0.8, pcm(9000), 0)
  orb.playback.push(0.6, new Float32Array(512).fill(0.2), 0)
  orb.step(20)
  orb.mic.reset()
  assert.ok(orb.step(40)[0] > 0)
  orb.playback.reset()
  orb.mic.push(0.8, pcm(9000), 40)
  assert.ok(orb.step(60)[0] > 0)
  orb.reset()
  assert.ok(orb.step(80).every(v => v === 0))
})

test('invalid levels cannot produce NaN geometry', () => {
  const orb = new MicOrb(72)
  orb.push(NaN, pcm(1000), 0)
  assert.ok(orb.step(20).every(v => v === 0))
})
