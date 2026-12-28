// One-time owner setup form (served only by the loopback setup server).
import { setupProblem } from './auth.js'

const $ = id => document.getElementById(id)
const csrf = document.querySelector('meta[name=csrf]').content
let pending = false

$('setupForm').addEventListener('submit', async e => {
  e.preventDefault()
  if (pending) return
  const v = { username: $('username').value.trim(), password: $('password').value, confirm: $('confirm').value }
  $('setupErr').textContent = ''
  const problem = setupProblem(v)
  if (problem) return void ($('setupErr').textContent = problem)
  pending = true
  $('create').disabled = true
  try {
    const res = await fetch('/api/setup', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(v),
    })
    const body = await res.json().catch(() => ({}))
    if (!res.ok) throw new Error(body.error || `Setup failed (HTTP ${res.status}).`)
    $('password').value = $('confirm').value = ''
    $('setupForm').hidden = true
    const url = typeof body.public_url === 'string' && body.public_url.startsWith('https://') ? body.public_url : null
    $('doneText').textContent = url
      ? `Now sign in at ${url} with your new username and password, on this computer or any other device.`
      : 'Now open your Hermes Voice address and sign in with your new username and password, on this computer or any other device.'
    $('done').hidden = false
  } catch (err) {
    $('setupErr').textContent = err.message
    $('create').disabled = false
  } finally {
    pending = false
  }
})
