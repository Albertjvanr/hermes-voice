// Only this device's numeric preference is stored. No call or account state.
export const rates = [1, 1.5, 2]
const key = 'hermes.voice.playbackRate'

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
