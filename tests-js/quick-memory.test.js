import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { memoryLabel, quickSuffix } from '../static/quick.js'

test('default-off Quick copy is unchanged', () => {
  for (const state of [undefined, 'off']) {
    assert.equal(quickSuffix(true, state), 'Read-only')
    assert.equal(quickSuffix(false, state), '')
  }
})

test('enabled or unavailable memory never says Read-only and states memory and actions accurately', () => {
  assert.equal(quickSuffix(true, 'on'), 'Memory on · No actions')
  assert.equal(quickSuffix(true, 'unavailable'), 'Memory unavailable · No actions')
  // The gateway engine can act, so it must never claim otherwise.
  assert.equal(quickSuffix(false, 'unavailable'), 'Memory unavailable')
})

test('Quick memory state is Off unless the server reports an exact known state', () => {
  assert.equal(memoryLabel('on'), 'On')
  assert.equal(memoryLabel('unavailable'), 'Unavailable')
  for (const state of [undefined, null, '', true, 'yes', 'off']) assert.equal(memoryLabel(state), 'Off')
})

test('Settings discloses Quick memory limits without adding anything to the call view', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  const main = html.slice(html.indexOf('id="call-view"'), html.indexOf('<dialog'))
  assert.doesNotMatch(main, /memoryState|memoryHelp/)
  const settings = html.match(/<dialog id="voiceSettings"[\s\S]*?<\/dialog>/)?.[0] || ''
  assert.match(settings, /id="memoryState">Off</)
  assert.match(settings, /Clear does not delete saved preferences/)
  assert.match(settings, /model provider/)
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.match(app, /\$\('memoryState'\)\.textContent = memoryLabel\(quickMemory\)/)
})
