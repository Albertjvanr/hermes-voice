// FIXTURE tests for the sign-in / setup form logic (fake api and fake form; no browser, no network).
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

import { createLoginController, loginBody, loginErrorMessage, passwordProblem, setupProblem, usernameProblem, SETUP_NOTICE } from '../static/auth.js'

function form(values, api) {
  const f = { values: { username: 'owner', password: 'correct horse battery', remember: false, ...values }, errors: [], busy: [], cleared: 0, ok: [] }
  const c = createLoginController({
    api,
    ui: { values: () => f.values, error: m => f.errors.push(m), busy: b => f.busy.push(b), clearPassword: () => { f.cleared++ } },
    onSuccess: async r => { f.ok.push(r) },
  })
  f.submit = () => c.submit()
  return f
}
const httpErr = status => Object.assign(new Error('x'), { status })

test('remember defaults to false and the body has exactly username/password/remember', async () => {
  const calls = []
  const f = form({}, async (path, opts) => { calls.push([path, opts]); return { csrf: 'c' } })
  await f.submit()
  assert.equal(calls[0][0], '/api/login')
  assert.equal(calls[0][1].method, 'POST')
  assert.deepEqual(JSON.parse(calls[0][1].body), { username: 'owner', password: 'correct horse battery', remember: false })
  assert.equal(f.ok.length, 1)
  assert.equal(f.cleared, 1)
})

test('remember checked is sent as boolean true; username is trimmed, password untouched', async () => {
  assert.deepEqual(loginBody({ username: '  owner ', password: ' pw with spaces ', remember: true }),
    { username: 'owner', password: ' pw with spaces ', remember: true })
  assert.equal(loginBody({ username: 'a', password: 'b', remember: 'yes' }).remember, false)
})

test('empty fields make no request', async () => {
  let n = 0
  const f = form({ password: '' }, async () => { n++ })
  await f.submit()
  assert.equal(n, 0)
  assert.match(f.errors.at(-1), /Enter your username and password/)
})

test('failed login shows a generic message, keeps the form usable, never leaks which field was wrong', async () => {
  const f = form({}, async () => { throw httpErr(401) })
  await f.submit()
  assert.equal(f.errors.at(-1), 'Invalid username or password.')
  assert.equal(f.ok.length, 0)
  assert.equal(f.cleared, 0)
  assert.deepEqual(f.busy, [true, false])
})

test('rate limit, bad request and network failures have distinct, non-secret messages', () => {
  assert.match(loginErrorMessage(httpErr(429)), /Too many attempts/)
  assert.match(loginErrorMessage(httpErr(400)), /valid username and password/)
  assert.match(loginErrorMessage(httpErr(401)), /^Invalid username or password/)
  assert.match(loginErrorMessage(new Error('boom')), /Cannot reach the server/)
})

test('double submit while pending sends one request', async () => {
  let n = 0
  let release
  const f = form({}, () => new Promise(r => { n++; release = () => r({ csrf: 'c' }) }))
  const p1 = f.submit()
  await f.submit()
  release()
  await p1
  assert.equal(n, 1)
})

test('setup validation mirrors the server rules', () => {
  assert.equal(usernameProblem('owner.1'), '')
  for (const bad of ['ab', '-abc', 'has space', 'x'.repeat(33), '']) assert.notEqual(usernameProblem(bad), '', bad)
  assert.equal(passwordProblem('x'.repeat(12)), '')
  assert.equal(passwordProblem('x'.repeat(128)), '')
  assert.notEqual(passwordProblem('x'.repeat(11)), '')
  assert.notEqual(passwordProblem('x'.repeat(129)), '')
  assert.match(setupProblem({ username: 'owner', password: 'x'.repeat(12), confirm: 'y'.repeat(12) }), /do not match/)
  assert.equal(setupProblem({ username: 'owner', password: 'x'.repeat(12), confirm: 'x'.repeat(12) }), '')
})

test('markup: labelled fields, autocomplete, default-unchecked remember, no token field, no terminal instructions', () => {
  const html = fs.readFileSync(new URL('../static/index.html', import.meta.url), 'utf8')
  assert.match(html, /<label for="username">/)
  assert.match(html, /<label for="password">/)
  assert.match(html, /autocomplete="username"/)
  assert.match(html, /autocomplete="current-password"/)
  assert.match(html, /<input id="remember"[^>]*type="checkbox"(?![^>]*checked)[^>]*>/)
  assert.match(html, /Remember this device for 30 days/)
  assert.match(html, /never keeps the microphone live/)
  assert.doesNotMatch(html, /id="token"|bootstrap|python -m|run\.sh/i)
  assert.doesNotMatch(html, /<form[^>]*method="get"/i)
  const setup = fs.readFileSync(new URL('../setup_ui/setup.html', import.meta.url), 'utf8')
  assert.equal((setup.match(/autocomplete="new-password"/g) || []).length, 2)
  assert.match(setup, /<label for="confirm">/)
  assert.doesNotMatch(setup, /<script(?![^>]*\bsrc=)/) // no inline script (CSP)
})

test('setup-required notice text is the agreed friendly message', () => {
  assert.equal(SETUP_NOTICE, 'Your account needs a one-time setup on your host computer. Then sign in here.')
})

test('app.js wires the form without ever writing the password to storage or the URL', () => {
  const js = fs.readFileSync(new URL('../static/app.js', import.meta.url), 'utf8')
  assert.doesNotMatch(js, /localStorage|sessionStorage|location\.(search|hash)/)
  assert.match(js, /addEventListener\('submit'/)
})
