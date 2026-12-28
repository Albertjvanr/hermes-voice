import test from 'node:test'
import assert from 'node:assert/strict'
import { Transcripts } from '../static/quick.js'
import { lineEl } from '../static/transcript.js'

// Minimal DOM: no HTML parser or dynamic attributes available to the renderer.
class Element {
  constructor(tag) { this.tag = tag; this.nodes = [] }
  append(...nodes) { this.nodes.push(...nodes) }
  set textContent(value) { this.nodes = [value] }
  get textContent() { return this.nodes.map(n => n.textContent ?? n).join('') }
  all(tag) { return this.nodes.flatMap(n => typeof n === 'string' ? [] : [...(n.tag === tag ? [n] : []), ...n.all(tag)]) }
}
const doc = { createElement: tag => new Element(tag) }
const raw = 'Two options.\n\n**North**\n- **Time:** 2 days\n- **Cost:** $20\n\n---\n### South\n• **Time:** 3 days'
for (const mode of ['quick', 'normal']) {
  test(`${mode}: fresh and retained rows use structure without editing history`, () => {
    const store = new Transcripts()
    store.add(mode, 'assistant', raw)
    for (const text of [raw, store.get(mode)[0].text]) {
      const row = lineEl(mode, 'assistant', text, doc)
      assert.equal(row.all('b')[0].textContent, mode === 'quick' ? 'Hermes' : 'Hermes')
      assert.deepEqual(row.all('li').map(n => n.textContent), ['Time: 2 days', 'Cost: $20', 'Time: 3 days'])
      assert.equal(row.all('ul').length, 2)
      assert.equal(row.all('h3').length, 2)
      assert.equal(row.all('strong')[0].textContent, 'Time:')
      assert.doesNotMatch(row.textContent, /\*\*|###|---/)
    }
    assert.deepEqual(store.get(mode), [{role: 'assistant', text: raw}])
  })
}

test('short answers, literal user input and malicious assistant content', () => {
  const bad = '<svg onload=alert(1)>[click](javascript:alert(1))'
  const row = lineEl('normal', 'assistant', `**${bad}**\n- <img src=x onerror=bad()>`, doc)
  for (const tag of ['img', 'svg', 'a', 'script']) assert.equal(row.all(tag).length, 0)
  assert.ok(row.textContent.includes(bad))
  assert.equal(lineEl('quick', 'user', '**literal**', doc).textContent, 'You **literal**')
  assert.equal(lineEl('quick', 'assistant', 'Of course.', doc).textContent, 'Hermes Of course.')
  assert.equal(lineEl('normal', 'assistant', '2026. This year.', doc).textContent, 'Hermes 2026. This year.')
})

test('numbered steps, CRLF, incomplete inline markup and ordinary punctuation', () => {
  const row = lineEl('normal', 'assistant', '1. **Save**\r\n2) Restart\r\n\r\n-3°C **later', doc)
  assert.deepEqual(row.all('ol')[0].all('li').map(n => n.textContent), ['Save', 'Restart'])
  assert.ok(row.textContent.includes('-3°C **later'))
})

test('spaced rules are not bullets and code examples remain literal', () => {
  const row = lineEl('quick', 'assistant', 'Options\n* * *\n- **One**\n- - -\n```md\n- **example**\n```', doc)
  assert.deepEqual(row.all('li').map(n => n.textContent), ['One'])
  assert.equal(row.all('pre')[0].textContent, '- **example**')
})
