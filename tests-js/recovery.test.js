import test from 'node:test'
import assert from 'node:assert/strict'
import {CallController} from '../static/call.js'
async function harness(mode='normal') {
 const h={sockets:[],time:0,track:{enabled:true,stop(){this.stopped=true}},events:[],ended:[],requests:[],played:0}
 const env={recover:true, now:()=>h.time,getUserMedia:async()=>({getTracks:()=>[h.track]}),makeCapture:(_,frame)=>{h.frame=frame;return {stop(){}}},
  openSocket(){const s={readyState:1,items:[],send(x){this.items.push(JSON.parse(x))},close(){this.readyState=3}};h.sockets.push(s);return s},
  setInterval:f=>{h.tick=f;return 1},clearInterval:()=>{h.tick=null},player:{stopAll(){},isPlaying:()=>false,enqueue(){h.played++}},abandon:x=>h.requests.push(x)}
 h.call=new CallController(env,{onState:x=>h.events.push(x),onEnded:x=>h.ended.push(x),onTranscript:(r,x)=>h.events.push(x),onError:x=>h.events.push(x),onActivity:c=>h.events.push(c),onResolved:()=>{}})
 h.receive=(s,m)=>s.onmessage({data:JSON.stringify(m)})
 await h.call.start({profile:'alpha',sessionId:'s1',mode,csrf:'c'});h.first=h.sockets[0];h.first.onopen()
 assert.equal(h.first.items[0].recover,true);h.receive(h.first,{type:'ready',resume:'ABC'})
 return h
}
for(const mode of ['quick','normal']) for(const seconds of [2,10,25,35])test(`disruption ${mode} ${seconds} seconds`,async()=>{
 const h=await harness(mode);const late=h.first.onmessage;h.first.onclose();assert.equal(h.call.state,'reconnecting');assert.equal(h.track.enabled,false)
 h.time=seconds*1000;h.tick()
 if(seconds>30){assert.deepEqual(h.ended,['resume_timeout']);assert.ok(h.track.stopped);return}
 const s=h.sockets.at(-1);s.onopen();assert.equal(s.items[0].resume,'ABC');assert.equal(s.items[0].mode,mode);assert.ok(!('profile' in s.items[0]))
 late({data:JSON.stringify({type:'transcript',role:'assistant',text:'stale'})})
 h.receive(s,{type:'resumed',resume:'DEF',busy:true,events:[{type:'transcript',role:'assistant',text:'restored',event_id:1,turn:1}],event_id:1})
 assert.equal(h.track.enabled,true);assert.equal(h.call.state,'thinking');assert.ok(h.events.includes('restored'));assert.ok(!h.events.includes('stale'))
 assert.deepEqual(s.items.map(x=>x.type),['hello','resume_ack','mute']);h.call.end();assert.equal(h.tick,null)
})
test('silent link, muted rejoin, stale progress, only accepted events',async()=>{
 const h=await harness();h.call.setMuted(true);h.time=9000;h.tick();assert.equal(h.call.state,'reconnecting')
 const s=h.sockets.at(-1);s.onopen();h.receive(s,{type:'resumed',resume:'DEF',busy:false,events:[],event_id:4});assert.equal(h.track.enabled,false);assert.equal(h.call.state,'muted')
 h.receive(s,{type:'activity',turn:1,event_id:2,code:'read'});assert.ok(!h.events.includes('read'));h.call.end()
})
test('background cancels upcoming retry and never restarts capture',async()=>{
 const h=await harness();h.first.onclose();const next=h.sockets.at(-1);const tick=h.tick;h.call.foregroundLost();h.time=12000;tick();next.onopen?.();assert.equal(h.sockets.length,2);assert.ok(h.track.stopped);assert.equal(h.requests.length,1);assert.equal(h.tick,null)
})
test('lost handshake retries only the resume; no initial prompt, audio or approval',async()=>{
 const h=await harness();h.first.onclose();let next=h.sockets.at(-1);next.onopen();next.onclose();h.time=3000;h.tick();next=h.sockets.at(-1);next.onopen();assert.equal(next.items.length,1);assert.equal(next.items[0].resume,'ABC');h.receive(next,{type:'closed',reason:'resume_failed'});assert.deepEqual(h.ended,['resume_failed']);assert.ok(h.track.stopped)
})
test('silent packet loss consumes grace instead of adding to it',async()=>{
 const h=await harness();h.time=9000;h.tick();h.time=31000;h.tick();assert.deepEqual(h.ended,['resume_timeout'])
})
test('permission loss stops reconnect attempts',async()=>{
 const h=await harness();h.first.onclose();h.track.readyState='ended';h.tick();assert.ok(h.track.stopped);assert.equal(h.tick,null)
})
test('lost final acknowledgement does not invite duplicate submission',async()=>{
 const h=await harness();h.call.awaiting='u2';h.first.onclose();const s=h.sockets.at(-1);s.onopen();h.receive(s,{type:'resumed',resume:'new',busy:false,events:[],event_id:0})
 assert.ok(h.events.some(x=>x.includes('unconfirmed')));assert.ok(!h.events.some(x=>x.includes('Please repeat')));h.call.end()
})
test('a second outage does not re-report missed audio from the previous turn',async()=>{
 const h=await harness();h.first.onclose();const s=h.sockets.at(-1);s.onopen();h.receive(s,{type:'resumed',resume:'new',busy:false,events:[],event_id:0,missed_audio:true,audio_seq:19})
 s.onclose();const next=h.sockets.at(-1);next.onopen();assert.equal(next.items[0].audio_seq,19);h.call.end()
})
test('lost approval receipt is not interpreted as permission',async()=>{
 const h=await harness();h.call.respondApproval('a','once');h.first.onclose();const s=h.sockets.at(-1);s.onopen();h.receive(s,{type:'resumed',resume:'new',busy:true,events:[],event_id:0})
 assert.ok(!s.items.some(x=>x.type==='approval'));assert.ok(h.events.some(x=>x.includes('unconfirmed')));h.call.end()
})
