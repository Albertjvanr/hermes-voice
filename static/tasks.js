// The server owns progress. No task data or sign-in identifiers in browser storage.
const labels = {
  running: 'Running', completed: 'Completed', failed: 'Failed',
  stale: 'Stale', needs_attention: 'Needs attention',
}

export function duration(task, now) {
  const end = task.state === 'running' ? now : task.updated
  const n = Math.max(0, Math.floor(end - task.started))
  const parts = [Math.floor(n / 60) % 60, n % 60]
  if (n >= 3600) parts.unshift(Math.floor(n / 3600))
  return parts.map(v => String(v).padStart(2, '0')).join(':')
}

// One outstanding read per visible profile. Abort on logout, page hide or switch,
// and also reject a late resolution if the underlying request can't be aborted.
export function watchTasks(load, render) {
  let active = null, timer, request
  async function refresh(profile) {
    const controller = request = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 10000)
    let delay = 5000
    try {
      const data = await load(profile, controller.signal)
      if (request !== controller) return
      if (data.profile !== profile || !Array.isArray(data.tasks)) throw new Error('Unexpected task response')
      render(data)
      if (!data.tasks.some(t => t.state === 'running')) delay = 15000
    } catch (e) {
      if (request !== controller) return
      render(e.status === 401 ? null : {unavailable:true})
      delay = 15000
    } finally {
      clearTimeout(timeout)
      if (request === controller) timer = setTimeout(() => refresh(profile), delay)
    }
  }
  return {
    select(profile) {
      if (active === profile) return
      active = profile
      clearTimeout(timer)
      request?.abort()
      request = null
      render(null)
      if (profile) refresh(profile)
    },
  }
}

function element(tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

function card(task) {
  const row = element('details', 'job')
  const summary = element('summary')
  const title = element('strong', '', task.title)
  const meta = element('span', 'meta')
  const clock = element('time')
  clock.setAttribute('role','timer')
  const stage = element('span', 'stage')
  const track = element('span', 'track')
  const fill = element('i')
  const list = element('ol')
  const stamps = element('p', 'stamps')
  track.append(fill)
  track.setAttribute('aria-hidden', 'true')
  summary.append(title, meta, stage, track)
  row.append(summary, list, stamps)
  let version = ''
  function update(t) {
    const next = `${t.state}:${t.done}:${t.updated}`
    if (next === version) return
    version = next
    row.dataset.state = t.state
    const known = Number.isInteger(t.percent)
    meta.replaceChildren(labels[t.state] + ' · ', clock)
    stage.textContent = (known ? `${t.percent}% · ` : '') + (t.steps[t.done] || 'All steps done')
    track.hidden = !known && t.state !== 'running'
    track.classList.toggle('indeterminate', !known)
    fill.style.width = known ? `${t.percent}%` : ''
    list.replaceChildren(...t.steps.map((name, i) => {
      const li = element('li', i < t.done ? 'done' : '')
      if (i === t.done) li.setAttribute('aria-current', 'step')
      li.append(element('span','sr',i < t.done ? 'Done: ' : i === t.done ? 'Current: ' : 'Pending: '),name)
      return li
    }))
    const stamp = seconds => new Date(seconds * 1000).toLocaleString([], {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})
    stamps.replaceChildren(element('span','',`Started ${stamp(t.started)}`),element('span','',`Updated ${stamp(t.updated)}`))
  }
  return {row, update, clock}
}

export function taskPanel($, load) {
  const panel = $('jobs'), list = $('jobList'), note = $('jobNote')
  const more = $('jobMore')
  function expand(all) {
    more.setAttribute('aria-expanded', String(all))
    more.textContent = all ? 'Show less' : 'Show all'
    if (!all) list.scrollTop = 0
  }
  more.onclick = () => expand(more.getAttribute('aria-expanded') !== 'true')
  const cards = new Map()
  let ticker
  return watchTasks(load, data => {
    clearInterval(ticker)
    const tasks = data?.tasks || []
    panel.hidden = !tasks.length && !data?.unavailable
    note.textContent = data?.unavailable ? 'Task status unavailable. Retrying…' : ''
    $('jobCount').textContent = tasks.length ? ` · ${tasks.length}` : ''
    for (const [id, c] of cards) {
      if (!tasks.some(t => t.id === id)) { c.row.remove(); cards.delete(id) }
    }
    if (!tasks.length) { expand(false); return }
    // Keep native disclosure state and keyboard focus through polling ticks.
    tasks.forEach((t, i) => {
      if (!cards.has(t.id)) cards.set(t.id, card(t))
      const c = cards.get(t.id)
      c.update(t)
      if (list.children[i] !== c.row && !list.contains(document.activeElement)) {
        list.insertBefore(c.row, list.children[i] || null)
      } else if (!c.row.isConnected) list.append(c.row)
    })
    const received = performance.now()
    function tick() {
      const now = data.now + (performance.now() - received) / 1000
      for (const t of tasks) cards.get(t.id).clock.textContent = duration(t, now)
    }
    tick()
    if (tasks.some(t => t.state === 'running')) ticker = setInterval(tick, 1000)
  })
}
