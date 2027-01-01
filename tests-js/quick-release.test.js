import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
test('Quick Call versioned playback and conversation engine label',()=>{
 const source = file=>readFileSync(new URL('../static/'+file,import.meta.url),'utf8')
 const version = source('index.html').match(/app\.js\?v=([\w-]+)/)[1]
 assert.ok(source('app.js').includes('playback.js?v='+version))
 for (const file of ['app.js','playback.js']) assert.ok(source(file).includes('speed.js?v='+version),file)
 assert.ok(source('app.js').includes('Live lookups · No actions'))
 assert.ok(source('app.js').includes('Hermes · Read-only'))
})
