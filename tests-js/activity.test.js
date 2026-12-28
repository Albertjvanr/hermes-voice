import test from 'node:test'
import assert from 'node:assert/strict'
import {label, elapsed} from '../static/activity.js'
test('only public activity codes; elapsed is a timer, not a percentage',()=>{
 assert.equal(label('weather')[0],'Checking weather');assert.equal(label('edit')[0],'Working');assert.equal(label('verify')[0],'Verifying');assert.equal(label('command')[1],'Running a command');assert.equal(label('raw argument'),null);assert.equal(label('__proto__'),null);assert.equal(elapsed(83000),'01:23')
})
