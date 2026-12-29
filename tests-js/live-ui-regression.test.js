import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

// Wiring regression found in real browser QA: the old handler deliberately ignored blur while connecting.
test('foreground blur is unconditional, including pending permission and provider startup', () => {
  const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.match(source, /addEventListener\('blur', lose\)/)
  assert.doesNotMatch(source, /addEventListener\('blur',[^\n]*connecting/)
})

test('trial diagnostics are opt-in inside Settings and not part of the call view', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  const main = html.slice(html.indexOf('id="call-view"'), html.indexOf('<dialog'))
  assert.ok(main.includes('id="quickCall"') && main.includes('id="call"'))
  assert.doesNotMatch(main, /liveSection|liveSummary|liveStatus|GPT-Live|Live trial/)
  const settings = html.match(/<dialog id="voiceSettings"[\s\S]*?<\/dialog>/)?.[0] || ''
  assert.match(settings, /Experimental features[\s\S]*GPT-Live/)
  assert.match(settings, /<details[^>]*id="liveSection"[^>]*>[\s\S]*Technical details[\s\S]*id="liveStatus"/)
  assert.doesNotMatch(settings, /<details[^>]*\bopen\b/)
  assert.match(html, /id="settingsButton"[^>]*aria-label="Settings"[^>]*hidden/)
})