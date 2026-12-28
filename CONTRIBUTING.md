# Before sharing a change

Use the [two-way guide](COLLABORATION.md) and a clean, isolated environment. Run from the reviewed checkout after installing [requirements](README.md). These tests use fixtures; they do not certify a real microphone, active gateway or provider credits.

```sh
.venv/bin/python -m unittest discover -s tests -q
node --test tests-js/*.test.js
git diff --cached --check
git diff --cached --stat
git diff --cached --no-ext-diff --no-textconv
gitleaks dir --redact=100 .
gitleaks git --redact=100 .
```

Some Python tests explicitly skip unless `VOICE_TEST_REPO` and optionally `VOICE_TEST_PLUGIN` point to reviewed Hermes and holographic plugin source. For those use the matching Hermes interpreter and a disposable home. Never point tests at an active profile or use real tokens. Record skipped tests separately. For UI changes test narrow and wide screens; for call changes check permission denial, interruption, loss of focus, reconnect, uncertain receipts and approval isolation. Label simulated vs physical tests.

Check ignored and untracked files, binary metadata, private identifiers and commit author/committer emails. Verify a public-safe Git identity **before** committing. Check every outgoing commit for secrets and identifying details as well as the final tree. Use only synthetic examples. If unsure, stop before pushing. Never attach raw test logs or provider output.

Write one short note explaining how the other installation can reproduce and verify the improvement. Explain any migration, risks and rollback. Use the PR template. Publishing is not deployment.
