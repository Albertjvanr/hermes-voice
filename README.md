# Hermes Voice

A self-hosted, single-owner browser companion for [Hermes Agent](https://hermes-agent.nousresearch.com/docs/). Bring your own installation, provider access and microphone. This project is independent of Nous Research. Cloning it gives you source code, not access to anyone’s agent.

**Working together?** Start with the [two-way collaboration guide](COLLABORATION.md). Give your coding agent the [handoff prompt](COLLABORATION.md#notifications-and-agent-handoff). See [contribution checks](CONTRIBUTING.md), [privacy](SECURITY.md) and [changes](CHANGELOG.md).

## Choose a call

- **Quick Call** takes no actions with the default `conversation` engine, and is read-only unless you enable [optional memory](#optional-quick-call-memory). Discuss a question, check public information or calculate. Public lookups require final speech recognition. Recent turns live in the server process until cleared or restarted. This is not a private offline model.
- **Full Call** uses your selected profile and saved conversation. It can take real actions under that profile’s permissions and approvals. Interrupting speech does not undo an action. Do not give anyone else your Voice login.
- Start explicitly, mute or interrupt, and expand the transcript or activity history. Keep the page visible. A short network loss can resume for up to 30 seconds without resubmitting requests or approvals. Hiding or locking ends audio. Check the transcript before repeating an uncertain request.

## Install on your own host

Use a trusted macOS or Linux account, Git, Python 3.13 with venv, and a modern browser. Node 22+ is for tests only. No frontend build required. This app uses internal Hermes interfaces; the reference source revision is `a428f5344f777ccafe389c79d5b09384abef1437`. Other revisions need compatibility checks. Do not replace a working Hermes installation just to match this revision.

1. Install and configure your own Hermes Agent using the linked official docs. Run `hermes doctor` and `hermes gateway status`. Full Call needs a running, attachable local gateway for the selected profile under the same OS user. Set up speech transcription in Hermes. For Quick, configure your own official Codex access in the default profile and select a supported exact model ID. No one else’s provider account is included.
2. [Fork and clone](COLLABORATION.md#first-time-setup) or clone the trusted source directly. From the checkout:

```sh
umask 077
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p "$HOME/.config/hermes-voice"
# First install only; never overwrite a working file.
cp -n .env.example "$HOME/.config/hermes-voice/voice.env"
```

3. Edit the **external** file. Set `VOICE_HERMES_REPO` to the absolute path containing `hermes_cli/`, and `VOICE_HERMES_WORKER_PYTHON` to the **matching Hermes Python executable**, not the `hermes` command or the small Voice venv. Set `VOICE_HERMES_QUICK_MODEL` for Quick Call. Leave passwords and API keys in their respective applications. Review the file before sourcing it; it is shell code. In every new shell:

```sh
. "$HOME/.config/hermes-voice/voice.env"
test -d "$VOICE_HERMES_REPO/hermes_cli" && test -x "$VOICE_HERMES_WORKER_PYTHON" || printf 'Check Hermes paths first.\n'
./run.sh status
```

4. If no owner exists, run `./run.sh setup` and open `http://127.0.0.1:8798` on that computer. The one-time form closes after enrollment or 15 minutes. Choose your own unique login. Never expose or proxy this port. If an owner already exists unexpectedly, stop and check the state path.
5. For a local-only HTTP test on that same machine:

```sh
VOICE_HERMES_INSECURE_COOKIE=1 ./run.sh serve
```

Open `http://127.0.0.1:8797`, sign in, select an agent and grant microphone permission. Check `/healthz` for web readiness; it does **not** verify providers. Test a harmless spoken question in each mode before trusting your setup. End the call, then Ctrl-C stops the foreground process.

**Phone access:** use a trusted HTTPS reverse proxy on the same host with WebSocket upgrades, preserved Host and Origin, no caching and access restrictions. Set `VOICE_HERMES_ALLOWED_ORIGINS` to your exact HTTPS origin (no path), leave secure cookies enabled, then run `./run.sh serve`. Proxy only the app port, never setup or the gateway. Phone localhost is the phone, not your server.

## Optional Quick Call memory

Off by default. When you enable it, Quick Call can save a few of your own stated preferences to an **existing** Hermes holographic memory store and use them when you ask about them. It never installs, configures or creates a provider or store, and needs the default `conversation` engine.

1. Run `./run.sh memory-scope`. The value ties the policy to the enrolled owner and changes if you enroll again.
2. Create a policy file **outside this checkout**, owned by you with mode `0600`:

```json
{
  "enabled": true,
  "owner_scope": "<output of memory-scope>",
  "profiles": {
    "default": {
      "store": "/absolute/path/to/default-home/memory_store.db",
      "slots": ["reply_length", "reply_format", "theme", "units", "time_format", "drink", "colour"]
    },
    "example-specialist": {
      "store": "/absolute/path/to/specialist-home/memory_store.db",
      "slots": ["units"],
      "aliases": ["garden project"]
    }
  }
}
```

3. Set `VOICE_HERMES_QUICK_MEMORY` to its absolute path and restart. Settings shows On, Off or Unavailable. To turn it off, blank the setting and restart.

**What is saved.** Only a whole utterance that is one plain English statement, such as “I prefer concise replies”, “I prefer bullet points”, “I use metric” or “My favourite drink is tea”. The store receives a fixed slot and value, never your words. Personal statements go to `default`. “For the garden project, I prefer metric” goes only to the profile with that exact alias. Repeats are ignored; a new value updates Quick's own record with a higher version and the previous value. Other records are never changed, merged or deleted.

**When.** In the background, after a confirmed Quick turn completes. Draft captions, reconnect replay, assistant replies, web results and interrupted turns are never used as a source. Full Call, Live and the `gateway` Quick engine are unaffected.

**Recall.** Only when a confirmed question asks about your own preferences, such as “What's my favourite drink?”. Matching facts go to your model provider with lookups turned off for that answer, and any prepared draft is discarded. Questions that look like public lookups never carry saved facts.

**It fails closed.** Writing needs a valid sign-in, the approved owner, the matching profile home, `memory.provider: holographic` with profile scope, and a configured database that is exactly the approved path. `memory.memory_enabled` must be absent or `true`. The plugin must not be disabled. `write_approval` under `memory`, `store` and `plugins.hermes-memory-store` must be absent or `false`. Write the approved path fully resolved, with no symbolic links in it. The plugin's `db_path` may start with `~/`, but not `~user`. The default profile cannot use a store under its `profiles/` directory. The store must be a regular file inside that profile's home, not linked, shared or writable by others.

**Limitations**

- Other phrasings and languages are skipped, and nothing announces a save. Saved reply preferences do not restyle other answers.
- The first question in a call can arrive before saved preferences have loaded. One job runs at a time in a short queue; extra or failed jobs are dropped, not retried.
- **Clear** ends the conversation but does not delete saved preferences. Remove them with your Hermes memory tools. Records you edit there stop being updated by Quick.
- Opening a store for a new value runs the installed plugin's own startup, which may maintain its schema. Each refresh makes a short-lived private copy of the store under the Voice state directory.
- Other Hermes surfaces that use the same profile store can see these records.
- With memory on or unavailable, Quick Call drops its “Read-only” label and shows the memory state with “No actions”. These preference records are the one thing it can write.
- The adapter relies on internal plugin interfaces, and its tests use only a synthetic provider. Verify it with a disposable home before using a real store.

## Troubleshooting and updates

- No profiles? Check the worker interpreter, matching source and OS account with an initialized default Hermes home. A listed profile does not prove its gateway is running.
- Quick unavailable? Check the explicit model, exact provider response ID, effort support, transcription and default-profile sign-in. Quick does not fall back to an action-capable gateway. Full uses its own model settings.
- No preview? Optional local English captions need a separate Python with Whisper, Torch and NumPy, plus the local `~/.cache/whisper/tiny.pt` weights. Final transcription is separate. Streaming also needs `ffmpeg` on PATH.
- Do not pull into a running installation. Review and test a separate checkout, record the previous commit, back up private state while stopped, then switch deliberately. See [updating and rollback](COLLABORATION.md#updating-an-installation).

## License

[MIT](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for attribution.
