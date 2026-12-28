// Microphone capture graph (AudioWorklet). Browser classes are injected so failures are unit-tested in node.
//
// The AudioContext is created by prepare() synchronously inside the Start click (iOS user-gesture rule) and
// handed to makeCapture() after getUserMedia resolves. makeCapture() returns {ready, stop}: `ready` rejects if
// the context cannot resume or the worklet module fails to load, so the controller can release the microphone
// instead of holding it with a dead graph (the old code left an unhandled rejection and a live mic).

export function makeCaptureFactory({ createContext, createNode, workletUrl }) {
  let primed = null

  function release() {
    const c = primed
    primed = null
    if (c) {
      try {
        const p = c.close()
        if (p && p.catch) p.catch(() => {})
      } catch {}
    }
  }

  return {
    /** Synchronously inside the user gesture. */
    prepare() {
      release()
      primed = createContext()
      try {
        const p = primed.resume()
        if (p && p.catch) p.catch(() => {})
      } catch {}
    },
    /** Close a context that prepare() made but makeCapture() never took (startup failed first). */
    release,
    makeCapture(stream, onFrame) {
      const ctx = primed || createContext()
      primed = null
      let node = null
      let dead = false
      const ready = (async () => {
        await ctx.resume() // explicit: a context made outside a gesture can still be suspended
        await ctx.audioWorklet.addModule(workletUrl)
        if (dead) return
        const src = ctx.createMediaStreamSource(stream)
        node = createNode(ctx)
        node.port.onmessage = e => !dead && onFrame(e.data.level, e.data.pcm.buffer)
        src.connect(node)
      })()
      return {
        ready,
        suspended: () => !dead && ['suspended','interrupted'].includes(ctx.state),
        resume() { if (this.suspended()) ctx.resume().catch(()=>{}) },
        stop() {
          dead = true
          if (node) node.port.onmessage = null
          try {
            const p = ctx.close()
            if (p && p.catch) p.catch(() => {})
          } catch {}
        },
      }
    },
  }
}
