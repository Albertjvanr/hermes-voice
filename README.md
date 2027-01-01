# Hermes Voice

A self-hosted, single-owner browser companion for [Hermes Agent](https://hermes-agent.nousresearch.com/docs/). Bring your own installation, provider access and microphone. This project is independent of Nous Research. Cloning it gives you source code, not access to anyone’s agent.

**Working together?** Start with the [two-way collaboration guide](COLLABORATION.md). Give your coding agent the [handoff prompt](COLLABORATION.md#notifications-and-agent-handoff). See [contribution checks](CONTRIBUTING.md), [privacy](SECURITY.md) and [changes](CHANGELOG.md).

## Choose a call

- **Quick Call** is read-only with the default `conversation` engine. Discuss a question, check public information or calculate. Public lookups require final speech recognition. Recent turns live in the server process until cleared or restarted. This is not a private offline model. **Settings → Quick Call pause** sets the wait after you stop speaking: Standard (1.1 s, default) or Fast (0.75 s), which may cut in during longer pauses. It is saved in this browser and applies from the next Quick Call.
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

## Troubleshooting and updates

- No profiles? Check the worker interpreter, matching source and OS account with an initialized default Hermes home. A listed profile does not prove its gateway is running.
- Quick unavailable? Check the explicit model, exact provider response ID, effort support, transcription and default-profile sign-in. Quick does not fall back to an action-capable gateway. Full uses its own model settings.
- No preview? Optional local English captions need a separate Python with Whisper, Torch and NumPy, plus the local `~/.cache/whisper/tiny.pt` weights. Final transcription is separate. Streaming also needs `ffmpeg` on PATH.
- Do not pull into a running installation. Review and test a separate checkout, record the previous commit, back up private state while stopped, then switch deliberately. See [updating and rollback](COLLABORATION.md#updating-an-installation).

## License

[MIT](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for attribution.
