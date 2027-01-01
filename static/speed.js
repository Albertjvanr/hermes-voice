// Only this device's speed and pause preferences are stored. No call or account state.
import { DEFAULT_SILENCE_MS } from './vad.js'

export const rates = [1, 1.5, 2]
const key = 'hermes.voice.playbackRate'
const pauseKey = 'voice.quickPause.v1'
const FAST_SILENCE_MS = 750

// Returns the end-of-turn silence for a new call. Only a Fast Quick Call differs from the default.
export function bindQuickPause(select, storage = () => window.localStorage) {
  let pause = 'standard'
  try {
    if (storage().getItem(pauseKey) === 'fast') pause = 'fast'
  } catch {}
  select.value = pause
  select.onchange = () => {
    pause = select.value === 'fast' ? 'fast' : 'standard'
    try { storage().setItem(pauseKey, pause) } catch {}
  }
  return mode => mode === 'quick' && pause === 'fast' ? FAST_SILENCE_MS : DEFAULT_SILENCE_MS
}

export function bindSpeed(button, change, storage = () => window.localStorage) {
  let rate = 1
  try {
    const saved = Number(storage().getItem(key))
    if (rates.includes(saved)) rate = saved
  } catch {} // Private browsing can disable storage entirely.

  const next = () => rates[(rates.indexOf(rate) + 1) % rates.length]
  function render() {
    button.textContent = `${rate}×`
    button.toggleAttribute('data-fast', rate !== 1)
    button.title = `Playback speed ${rate}×. Change to ${next()}×`
    button.setAttribute('aria-label', button.title)
  }
  button.onclick = () => {
    rate = next()
    change(rate)
    render()
    try { storage().setItem(key, String(rate)) } catch {}
  }
  render()
  return () => rate
}
