import test from 'node:test'
import assert from 'node:assert/strict'
import {activityPanel, railStage} from '../static/activity.js'
import {watchTasks, duration} from '../static/tasks.js'
import {makePlayer} from '../static/playback.js'

test('only explicit public lookup events mean research', () => {
  for (const name of ['search','web','weather','exchange']) assert.equal(railStage(name),'research')
  for (const name of ['calculate','read','history','command','working','files']) assert.equal(railStage(name),'working')
  for (const name of ['__proto__','unknown','approval','muted','reconnecting','lookup_failed','ended']) assert.equal(railStage(name),null)
  assert.equal(railStage('transcribing'),'understanding')
  for (const name of ['listening','thinking','preparing','speaking']) assert.equal(railStage(name),name)
})

test('activity rail ignores old turns, offline replay and late tools over playback; ends cleanly', () => {
  const nodes = {}
  const node = () => ({dataset:{},children:[],append(...values){this.children.push(...values)},replaceChildren(){this.children=[]}})
  const $ = id => nodes[id] ||= node()
  globalThis.document = {createElement:node}
  const p = activityPanel($), rail = $('voiceRail')
  function state(s) { $('app').dataset.state = s; p.state(s) }
  try {
    state('listening'); assert.equal(rail.dataset.stage,'listening')
    p.show('transcribing',1); assert.equal(rail.dataset.stage,'understanding')
    state('thinking'); p.show('web',2); p.show('read',1)
    assert.equal(rail.dataset.stage,'research')
    p.show('preparing',2); assert.equal(rail.dataset.stage,'preparing')
    state('speaking'); p.show('search',2); assert.equal(rail.dataset.stage,'speaking')
    state('listening'); assert.equal(rail.dataset.stage,'listening')
    assert.match($('clock').textContent,/^\d+:\d\d$/)
    assert.ok($('stepLog').children.every(row=>/^\d+:\d\d$/.test(row.children[1].textContent)))
    state('reconnecting'); p.show('web',3,true); assert.ok(rail.hidden)
    state('muted'); assert.ok(rail.hidden)
    p.state('muted', {quickIdle:true})
    assert.equal($('stepLog').children.at(-1).children[0], 'Muted')
  } finally {p.end(); delete globalThis.document}
  assert.ok(rail.hidden); assert.equal(rail.dataset.stage,undefined); assert.equal($('clock').textContent,'')
})

test('task poll discards a late response after profile changes and stops on logout', async () => {
  const replies = {}, seen=[]
  const feed = watchTasks(name=>new Promise(resolve=>{replies[name]=resolve}), value=>seen.push(value))
  try {
    feed.select('alpha'); feed.select('beta')
    replies.beta({profile:'beta', tasks:[{title:'B'}]}); await Promise.resolve()
    replies.alpha({profile:'alpha', tasks:[{title:'A'}]}); await Promise.resolve()
    assert.equal(seen.at(-1).tasks[0].title,'B')
    feed.select('alpha'); feed.select(null); replies.alpha({profile:'alpha',tasks:[{}]})
    await Promise.resolve(); assert.equal(seen.at(-1),null)
  } finally {feed.select(null)}
})

test('task duration uses server time, freezes on stop, no negative values',()=>{
  const task = {started:100,updated:170,state:'running'}
  assert.equal(duration(task,200),'01:40')
  assert.equal(duration(task,99),'00:00')
  for (const state of ['failed','completed','stale','needs_attention']) assert.equal(duration({...task,state},1000),'01:10')
})

test('playback start requires an actual source, not queued or failed audio', async () => {
  let starts = 0, ready
  const context = {
    createBufferSource: () => ({ connect(){}, start(){}, stop(){} }),
    decodeAudioData: () => new Promise((resolve,reject) => { ready = {resolve,reject} }),
  }
  const p = makePlayer({createContext:()=>context, onStart:()=>starts++})
  p.enqueue(new ArrayBuffer(1), {turn:1})
  assert.equal(p.isPlaying(), true); assert.equal(p.hasSource(), false)
  ready.reject(new Error('decode')); await Promise.resolve(); assert.equal(starts, 0)
  p.enqueue(new ArrayBuffer(1), {turn:1}); p.pause(); ready.resolve({duration:1}); await Promise.resolve()
  assert.equal(starts, 0); p.resume(); assert.equal(starts, 1); assert.ok(p.hasSource())
  p.enqueue(new ArrayBuffer(1), {turn:1}); p.stopAll(); ready.resolve({duration:1}); await Promise.resolve()
  assert.equal(starts, 1); assert.equal(p.hasSource(), false); p.close()
})

test('a mismatched profile or failed read cannot leave another task in view',async()=>{
  const seen=[]
  const feed=watchTasks(async profile=>{
    if(profile==='alpha') return {profile:'beta',tasks:[{title:'wrong profile'}]}
    throw new Error('private details')
  },value=>seen.push(value))
  try {
    for(const name of ['alpha','beta']) {
      feed.select(name);await Promise.resolve();assert.deepEqual(seen.at(-1),{unavailable:true})
    }
  } finally {feed.select(null)}
})
