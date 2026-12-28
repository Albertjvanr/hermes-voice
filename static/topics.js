// Topic list model for the agent/topic selectors. DOM-free so the races are unit-tested in node.
//
// * Every load clears the list at once (another agent's conversations are never shown, and Start can never
//   pair the new agent with the old agent's topic id) and only the NEWEST request may fill it.
// * adopt() inserts + selects the real conversation id a new call reports, so End then Start resumes that
//   conversation instead of creating another one.

export const NEW_TOPIC = '__new__'

export class TopicModel {
  /** render({profile, topics: [{id,label}], selected}), busy(bool), error(msg) */
  constructor({ fetchSessions, render, busy, error }) {
    this.fetchSessions = fetchSessions
    this.renderFn = render
    this.busyFn = busy || (() => {})
    this.errorFn = error || (() => {})
    this.gen = 0
    this.profile = null
    this.topics = []
    this.selected = NEW_TOPIC
  }

  _render() {
    this.renderFn({ profile: this.profile, topics: this.topics, selected: this.selected })
  }

  async load(profile, { select } = {}) {
    const gen = ++this.gen
    this.profile = profile
    this.topics = []
    this.selected = NEW_TOPIC
    this._render()
    this.busyFn(true)
    try {
      const sessions = await this.fetchSessions(profile)
      if (gen !== this.gen) return // a newer agent selection owns the list now
      this.topics = sessions.map(s => ({ id: s.id, label: s.title || s.preview || String(s.id).slice(0, 12) }))
      this.selected = select && this.topics.some(t => t.id === select) ? select : NEW_TOPIC
      this._render()
    } catch (e) {
      if (gen === this.gen) this.errorFn('Could not load conversations: ' + (e && e.message))
    } finally {
      if (gen === this.gen) this.busyFn(false)
    }
  }

  /** A call on `profile` reported its real conversation id. Ignored if the user has since moved to another agent. */
  adopt(profile, sessionId) {
    if (!sessionId || profile !== this.profile) return
    if (!this.topics.some(t => t.id === sessionId)) this.topics = [{ id: sessionId, label: 'This conversation' }, ...this.topics]
    this.selected = sessionId
    this._render()
  }

  select(id) {
    this.selected = id
  }

  invalidate() {
    this.gen++
    this.topics = []
    this.selected = NEW_TOPIC
    this.profile = null
    this.busyFn(false)
  }
}
