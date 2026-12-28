import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

// Wiring regression found in real browser QA: the old handler deliberately ignored blur while connecting.
test('foreground blur is unconditional, including pending permission and provider startup', () => {
  const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.match(source, /addEventListener\('blur', lose\)/)
  assert.doesNotMatch(source, /addEventListener\('blur',[^\n]*connecting/)
})

test('unavailable trial details do not displace the primary call controls', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  assert.ok(html.indexOf('id="call"') < html.indexOf('id="liveSection"'))
  assert.match(html, /<details[^>]*id="liveSection"[^>]*>/)
  assert.doesNotMatch(html, /<details[^>]*id="liveSection"[^>]*\bopen\b/)
})
