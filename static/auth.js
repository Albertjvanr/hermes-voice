// Sign-in / setup form logic with no DOM access, so it can be unit-tested with fakes.
// The password is only ever sent in the JSON body of a same-origin POST; it is never stored, logged or put in a URL.

export const USERNAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$/
export const PASSWORD_MIN = 12
export const PASSWORD_MAX = 128
export const SETUP_NOTICE = 'Your account needs a one-time setup on your host computer. Then sign in here.'

export function usernameProblem(u) {
  return typeof u === 'string' && USERNAME_RE.test(u.trim())
    ? ''
    : 'Username must be 3-32 characters: letters, digits, dot, dash or underscore, starting with a letter or digit.'
}

export function passwordProblem(p) {
  if (typeof p !== 'string' || p.length < PASSWORD_MIN) return `Password must be at least ${PASSWORD_MIN} characters.`
  if (p.length > PASSWORD_MAX) return `Password must be at most ${PASSWORD_MAX} characters.`
  return ''
}

export function loginBody({ username, password, remember }) {
  return { username: String(username ?? '').trim(), password: String(password ?? ''), remember: remember === true }
}

export function loginErrorMessage(err) {
  if (err && err.status === 429) return 'Too many attempts. Wait a few minutes and try again.'
  if (err && err.status === 400) return 'Enter a valid username and password.'
  if (err && typeof err.status === 'number') return 'Invalid username or password.' // deliberately generic
  return 'Cannot reach the server. Check your connection and try again.'
}

// ui: { values() -> {username,password,remember}, error(msg), busy(bool), clearPassword() }
// api(path, {method, body}) -> parsed JSON, rejecting with an Error that has .status on HTTP failure.
export function createLoginController({ api, ui, onSuccess }) {
  let pending = false
  return {
    async submit() {
      if (pending) return
      const v = ui.values()
      ui.error('')
      if (!String(v.username ?? '').trim() || !v.password) return ui.error('Enter your username and password.')
      pending = true
      ui.busy(true)
      try {
        const r = await api('/api/login', { method: 'POST', body: JSON.stringify(loginBody(v)) })
        ui.clearPassword()
        await onSuccess(r)
      } catch (e) {
        ui.error(loginErrorMessage(e))
      } finally {
        pending = false
        ui.busy(false)
      }
    },
  }
}

// Setup page (served only by the loopback setup server). Returns '' when valid, else a message.
export function setupProblem({ username, password, confirm }) {
  return usernameProblem(username) || passwordProblem(password) || (password !== confirm ? 'The passwords do not match.' : '')
}
