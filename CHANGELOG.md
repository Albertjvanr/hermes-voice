# Changes

## Unreleased — initial standalone candidate

- Added optional Quick Call memory, off by default. A private operator policy allows named profiles to save a small fixed set of stated preferences to an existing holographic store. New data handling: enabled stores can be written, and recalled preferences reach the model provider. To roll back, blank `VOICE_HERMES_QUICK_MEMORY` and restart; saved records stay in the Hermes store. See the README for setup and limitations.

- Moved GPT-Live diagnostics off the call screen. While signed in and between calls, open Settings → Experimental features → Technical details to view them.

- Single-owner setup and loopback service. Keep application state outside source control.
- Quick conversation with limited information lookups and Full profile calls with gateway approvals.
- Interruption, optional captions and streaming, playback speed, activity, transcripts and bounded reconnect.
- Independent fork workflow and a local comparison helper. No automatic deployment or shared private memory.

For releases, record a reviewed `vMAJOR.MINOR.PATCH` tag, exact commit, compatible Hermes revision, changes in permissions or data handling, setup changes, tests and rollback instructions. No release is implied by this entry.
