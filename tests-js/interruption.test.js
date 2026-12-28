import test from 'node:test'
import assert from 'node:assert/strict'
import { makePlayer } from '../static/playback.js'

function audio() {
  const sources = [], decodes = []
  const ctx = { currentTime: 0, destination: {}, resume() {}, close() {},
    createBufferSource() { const s = { connect() {}, disconnect() {}, stop() { this.stopped = true }, start(when, offset) { this.offset = offset } }; sources.push(s); return s },
    decodeAudioData() { return new Promise(resolve => decodes.push(resolve)) },
  }
  return { ctx, sources, decodes, p: makePlayer({ createContext: () => ctx }) }
}
const settle = () => new Promise(r => setImmediate(r))
test('a streamed sentence is only heard once, after its last part plays', async () => {
  const a = audio()
  for(const more of [true,true,false])a.p.enqueue(new ArrayBuffer(1),{turn:2,text:'Entire thought.',more})
  for(const i of [1,2,0])a.decodes[i]({duration:0.6})
  await settle()
  for(const i of [0,1,2]){
    assert.equal(a.p.heard().completed,'')
    assert.equal(a.p.heard().partial,'Entire thought.')
    a.sources[i].onended()
  }
  assert.equal(a.p.heard().completed,'Entire thought.')
  assert.equal(a.p.isPlaying(),false)
})
test('interruption drops unsent tail and late packet decodes', async () => {
  const a=audio()
  for(const more of [true,false])a.p.enqueue(new ArrayBuffer(1),{turn:3,text:'Dropped.',more})
  a.decodes[0]({duration:0.6});await settle()
  a.p.pause();a.p.stopAll();a.decodes[1]({duration:0.6});await settle();a.p.resume()
  assert.equal(a.sources.length,1);assert.equal(a.sources[0].stopped,true);assert.equal(a.p.heard().completed,'')
})
test('pause preserves current sentence offset, later decode and sentence order; completed-only heard context', async () => {
  const a = audio()
  a.p.enqueue(new ArrayBuffer(1), { turn: 1, text: 'First sentence.' })
  a.decodes[0]({ duration: 5 }); await settle()
  a.ctx.currentTime = 2
  a.p.pause()
  assert.equal(a.sources[0].stopped, true)
  assert.deepEqual(a.p.heard(), { turn: 1, completed: '', partial: 'First sentence.' })
  a.p.enqueue(new ArrayBuffer(1), { turn: 1, text: 'Second sentence.' })
  a.decodes[1]({ duration: 4 }); await settle()
  assert.equal(a.sources.length, 1, 'late decode cannot restart paused playback')
  a.p.resume()
  assert.equal(a.sources[1].offset, 2)
  a.sources[1].onended()
  assert.equal(a.sources.length, 3)
  assert.equal(a.p.heard().completed, 'First sentence.')
  assert.equal(a.p.heard().partial, 'Second sentence.')
})
test('commit/End discards paused buffers and pending decodes; resume cannot revive them', async () => {
  const a = audio()
  a.p.enqueue(new ArrayBuffer(1), { turn: 1, text: 'Old' })
  a.p.pause(); a.p.stopAll(); a.decodes[0]({ duration: 5 }); await settle()
  a.p.resume()
  assert.equal(a.sources.length, 0)
  a.p.close(); a.p.resume()
  assert.equal(a.p.isPlaying(), false)
})
