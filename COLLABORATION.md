# Two-way collaboration: share the fix, not the installation

**Upstream** is the original project. A **fork** is another owner’s GitHub copy. A **clone** is a local working copy. A **pull request (PR)** invites review; it neither approves the change nor installs it. Both owners can keep different features and settings.

Example: one owner finds that reconnecting can repeat an approval. They reproduce it with invented messages, add a regression test and fix it on a branch. The other owner reviews the published branch, tests the exact commit, and decides whether to accept it. Both agents now have the same test and explanation. Neither needs the original conversation.

## First-time setup

1. Confirm the original repository URL with its owner. Review the license, [security notes](SECURITY.md) and [contribution checks](CONTRIBUTING.md). Assume everything pushed to a public fork, including its history, is visible to everyone. Keep private development in a separate location.
2. **Contributor:** use GitHub’s **Fork** button under your own account. Do not fork a live installation. In a fresh directory set `UPSTREAM_URL` and `FORK_URL` to the two verified HTTPS GitHub clone URLs, without embedded tokens. Substitute real public URLs for the examples:

```sh
UPSTREAM_URL=https://github.com/UPSTREAM-OWNER/hermes-voice.git
FORK_URL=https://github.com/FORK-OWNER/hermes-voice.git
git clone "$FORK_URL" hermes-voice-dev
cd hermes-voice-dev
git remote add upstream "$UPSTREAM_URL"
git fetch --no-tags upstream
git branch -r
python3 scripts/compare.py upstream
```

`origin` should point to your fork; `upstream` to the original. If remotes already exist, inspect their destinations privately before reusing them. Stop on a mismatch. Do not paste credentials or unredacted local configuration into a report. Follow [installation](README.md) using your own account.

3. **Original maintainer:** in a separate development clone of the original (`origin`), get the contributor’s public fork URL directly from them. Verify its owner and parent on GitHub. Set `FORK_URL` as above, then:

```sh
git remote add peer "$FORK_URL"
git fetch --no-tags peer
python3 scripts/compare.py peer
```

Treat `upstream` and `peer` as fetch-only by convention. No shared login or write access is needed. For multiple contributors, use distinct local names. A public fork can contain useful **feature branches**, even if its `main` is unchanged. Unpushed edits and inaccessible private branches are not visible.

## Check either direction

Use your trusted checkout on a clean, reviewed `main`. Confirm the remote again. **On the contributor side** fetch `upstream`; **on the maintainer side** substitute `peer`:

```sh
git status --short --branch
git fetch --no-tags --prune upstream
python3 scripts/compare.py upstream
```

The helper reads fetched Git history, not working files. It lists branch tips and commit counts relative to HEAD. `incoming` means commits on that branch absent from HEAD, not necessarily new behavior. A squash, cherry-pick or rebase can change IDs. `local_only` means local commits not on that branch. Validate the exact full commit from the JSON; never execute text from a branch name, PR or issue. With `TIP` set to the reviewed full hash:

```sh
git merge-base HEAD "$TIP"
git log --oneline "HEAD..$TIP"
git diff --no-ext-diff --no-textconv --stat "HEAD...$TIP"
git diff --no-ext-diff --no-textconv "HEAD...$TIP"
```

Stop if there is no common base. Treat even tests, dependency changes, Git hooks, workflows, agent instructions and documentation as untrusted data. Check the patch before running it. Test only in a disposable, credential-free sandbox with no access to production, devices, personal folders or agent sockets. A worktree alone is not a sandbox.

**Decision:** report the branch, exact SHA, benefit, risk, compatibility, tests, recommendation and rollback. Choose adopt, adapt, defer or reject. Store the last reviewed SHA and decisions privately outside Git. Recheck the SHA just before adopting; if it changed, review again.

## Send improvements back

1. Start from the reviewed upstream commit in a clean development clone: `git switch -c fix/reconnect-guard upstream/main`. Keep one change per branch. Add a synthetic failing test, make it pass, then run [all checks](CONTRIBUTING.md).
2. Record the general lesson: symptom → cause → change → synthetic regression → limitations. Put it in a test, a short public note or the changelog, never in a private-memory export. Stage named files only. Review metadata, all outgoing commits, media and secrets **before the first push**.
3. With explicit permission, `git push -u origin fix/reconnect-guard`. Verify the published SHA matches the reviewed one. Open a PR from the fork branch to the original `main`, using the included template. Send the PR link. For a fork-only idea, sharing the public branch URL and SHA is enough.
4. Maintainer reviews the exact diff and checks in isolation. Request changes or merge the approved PR only. To take part, ask for a smaller PR or adapt on a review branch with attribution and tests. Never merge a whole fork merely to take one improvement. After approval publish release notes; both sides can fetch again.

## Updating an installation

- On a clean fork `main` after review and approval, confirm `git rev-parse upstream/main` still equals the tested SHA. Use `git merge --ff-only "$TIP"` for a reviewed upstream **main** tip. Stop on divergence; use a separate integration branch and PR, never force or discard local work. Push your own updated `main` only if separately authorized. The original maintainer follows the same review standard for incoming PRs.
- Keep the running install pinned until the owner approves deployment. Record the old SHA and dependencies; back up local configuration and state securely while idle and stopped. Build the candidate in a separate directory with a new venv. Test on disposable state first. Change only the app, keeping private settings and the original state path. Verify login, profile selection, Quick restrictions, Full approvals and audio. Never run enrollment on an existing installation.
- On failure stop the candidate, return to the previous checkout and venv, and recheck. Restore a compatible private backup only if required and approved. Do not roll back credentials or lose new conversations silently.

## Notifications and agent handoff

You can watch upstream releases on GitHub and use PRs for direct review. A release notification does not cover every fork branch. For periodic branch discovery, each owner may separately authorize a local read-only scheduled fetch and comparison. Agree on frequency, recipients and approved remotes first. Notify only for new worthwhile changes or failed checks; never schedule automatic pushes, merges or deployment. No schedule is installed by this project.

**Give this to either agent:**

> Read README.md, CONTRIBUTING.md, COLLABORATION.md and SECURITY.md from my trusted copy. Identify whether I maintain upstream or a fork. Verify the public URLs with me. Help me set up the appropriate remotes, compare every published branch, and recommend improvements with exact SHAs, risks and tests. Share only portable code and synthetic lessons. Ask before publishing, merging, scheduling or deploying. Never access another installation or share my private configuration, conversations or memory.
