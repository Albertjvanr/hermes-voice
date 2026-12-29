# Changes

## Unreleased — initial standalone candidate

- Quick Call: mute after speech detection ends no longer drops a question during
  transcription. Mute still discards partial capture and unconfirmed drafts. To
  verify, mute during Understanding: expect one reply, then Muted. Short opening
  sentences can play without waiting for the next sentence. No first text within
  12 seconds of submission (30 seconds for a lookup once dispatched) releases the
  turn with a retry notice instead of resending it. No settings migration; revert
  the change and restart Voice to roll back.

- Moved GPT-Live diagnostics off the call screen. While signed in and between calls, open Settings → Experimental features → Technical details to view them.

- Single-owner setup and loopback service. Keep application state outside source control.
- Quick conversation with limited information lookups and Full profile calls with gateway approvals.
- Interruption, optional captions and streaming, playback speed, activity, transcripts and bounded reconnect.
- Independent fork workflow and a local comparison helper. No automatic deployment or shared private memory.

For releases, record a reviewed `vMAJOR.MINOR.PATCH` tag, exact commit, compatible Hermes revision, changes in permissions or data handling, setup changes, tests and rollback instructions. No release is implied by this entry.
