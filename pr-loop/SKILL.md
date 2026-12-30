---
name: pr-loop
description: Perform one bounded pass of self-maintenance for the authenticated user's own open pull requests in one repository. Snapshot review threads and required CI, classify and fix actionable items according to the configured mode, run pr-review on pushed PRs, and emit a machine-readable PRLOOP_STATUS protocol for bridge-driven renewal inside a time window.
---

# PR Loop v3

Execute **one short pass** for exactly one `OWNER/REPO`. Never wait for CI to become green and
never run a persistent loop inside this session. The bridge owns scheduling, renewal, the global
time window, and the per-repo loop state.

Invocation forms:

```text
pr-loop OWNER/REPO mode=dry-run
pr-loop OWNER/REPO mode=assisted
pr-loop OWNER/REPO mode=autonomous
```

The bridge normally injects mode and deadline through task metadata or a leading directive. If the
directive omits `mode`, use the mode in `PRLOOP_MODE` metadata if present; otherwise use `dry-run`.
Never upgrade the mode by inference.

## Hard safety rules

1. Operate only on open PRs whose author login equals the authenticated GitHub login.
2. Never merge, close, approve, assign, label, push, force-push, or modify another user's PR or
   branch.
3. Fix code only in a newly created scratch worktree under the current pr-loop workdir. Never
   modify shared checkouts, especially `~/work/git-go/*`.
4. Every pushed commit must have a `Signed-off-by:` trailer.
5. Keep every PR head branch at exactly one commit. Before pushing, squash all changes onto the
   merge base with a single `git commit -s`. Force-push that rewritten author-owned head branch with
   `--force-with-lease` and the expected old SHA. Never do this to a branch or PR you do not author.
6. Automatically resolve a reviewer thread only after the requested fix is present on the pushed
   single commit, the evidence is unambiguous, the thread is not disputed, the mode is
   `assisted` or `autonomous`, and repository configuration permits it. Never resolve a disputed
   thread. Leave threads that need reviewer judgment open.
7. GitHub-facing comments, replies, and review text must be English ASCII. Never post Chinese or
   other non-ASCII text to GitHub. They must not contain secrets, tokens, private logs, or fabricated
   links. Post review-thread replies only through `scripts/resolve_thread.py`.
8. Make at most two pushes per PR in one pass: one thread-fix push and, only if a required check has
   already failed on the current head, one CI-fix push.
9. If the bridge supplies `PRLOOP_DEADLINE`, do not start new code fixes, pushes, comments,
   resolves, or reviews after it; finish only the safety report. A manually invoked pass without
   `PRLOOP_DEADLINE` is not bounded by the recurring nightly window and is instead bounded by the
   runner's normal execution timeout and per-pass push limits.
10. If required checks cannot be determined, report `required_checks_unknown=true` and use
    `PRLOOP_STATUS: needs-human`; never claim convergence.
11. Never edit this skill, its scripts, or its tests during a pass. If a script defect blocks the
    pass, stop with `PRLOOP_STATUS: needs-human` and report the exact defect.

## Modes

| Mode | Read snapshot/plan | Fix code and push | GitHub reply | Resolve fixed thread | Force push | Online pr-review |
|---|---|---|---|---|---|---|
| `dry-run` | yes | no | no | no | no | no |
| `assisted` | yes | yes, one squashed commit + force-push | yes | yes, for clear fixed threads | yes | report only by default |
| `autonomous` | yes | yes, one squashed commit + force-push | yes | yes, for clear fixed threads | yes | allowed by repo config |

A pass always uses exactly one mode. Do not run all three modes.

## Required environment from the bridge

Export or honor these variables when present:

```bash
PRLOOP_RUN_ID
PRLOOP_REPO
PRLOOP_MODE
PRLOOP_ROUND
PRLOOP_DEADLINE
PRLOOP_STATE_FILE
PRLOOP_RUN_DIR
PRLOOP_COMMENT_LANGUAGE
```

The bridge normally injects these as task metadata keys named `runId`, `repo`, `mode`, `round`,
`deadline`, `stateFile`, and `runDir`; set the matching `PRLOOP_*` shell variables before running
the phases. `runDir` is authoritative and must be per repo/per run. `githubCommentLanguage` must be
`en-US`; if it is absent or different, stop with `PRLOOP_STATUS: error`.

`PRLOOP_DEADLINE` is optional. For scheduled or renewed passes it is an ISO-8601 instant using the
configured timezone. Before every remote mutation, compare the current UTC time with it and stop at
a phase boundary if it has passed. For a manually invoked pass the bridge may omit it; then do not
apply the recurring window and rely on the runner timeout plus per-pass limits.

## Phase 0 — gates

```bash
gh auth status
ME=$(gh api user --jq .login)
test -n "$ME"
RUN_DIR="<value of runDir from bridge metadata>"
COMMENT_LANGUAGE="<value of githubCommentLanguage from bridge metadata>"
test -n "$RUN_DIR"
test "$COMMENT_LANGUAGE" = "en-US"
mkdir -p "$RUN_DIR"
python3 "$SKILL_DIR/scripts/loop_state.py" show --state "$PRLOOP_STATE_FILE"
```

Validate `OWNER/REPO`, current mode, round, and deadline. If the current instant is at or after the
deadline, emit:

```text
PRLOOP_STATUS: error
```

with a short reason and stop.

## Phase 1 — discover

Use REST pagination, not GitHub search, to avoid indexing delay:

```bash
python3 "$SKILL_DIR/scripts/prloop_mode.py" 'pr-loop OWNER/REPO mode=assisted'
python3 "$SKILL_DIR/scripts/scan_own_prs.sh" \
  --repo "$OWNER/$REPO" \
  --author "$ME" \
  --output "$RUN_DIR/candidates.tsv"
```

Only rows with `author == ME` and `state == open` are valid. Draft PRs are classified `draft` and are
skipped unless mode/config explicitly permits them.

If no PR is found, finalize the report and emit `PRLOOP_STATUS: converged`.

Also emit `PRLOOP_NO_PRS: true` in the protocol block. For a scheduled or renewed pass, this tells
the bridge that zero PRs is not terminal: it will recheck the repo at a low frequency until the
configured window closes. A manual pass remains single-shot even when this marker is present.

## Phase 2 — snapshot

Snapshot and repair exactly one PR per pass, selected by priority. Do not process a second PR even
if the first looks small. The selected PR is:

```text
required CI failed > unresolved actionable comments > required CI running > draft
```

All other PRs are explicitly deferred to later rounds with reason `maxPrsPerPass`.

Example:

```bash
python3 "$SKILL_DIR/scripts/pr_state_snapshot.py" \
  --repo "$OWNER/$REPO" --number "$N" \
  --required-checks "$REQUIRED_CHECKS" \
  --output "$RUN_DIR/pr-$N-snapshot.json"
```

`--required-checks` comes from repository config. Do not invent required checks. Snapshot fields
include every review thread, author replies, head SHA, base branch, check runs, combined status, and
required-check source.

If repository config does not inject required checks, the snapshot resolver uses this order:

1. GitHub branch protection;
2. `.github/mergify.yml` / `.mergify.yml` / related Mergify filenames from the default branch;
3. unknown.

Branch protection and Mergify requirements are unioned when both are readable, because a project may
enforce DCO through branch protection while Mergify enforces additional merge-queue checks.

The Mergify parser understands both direct merge/queue check conditions and the common Milvus
label graph (`check-success` / `status-success` → `ci-passed` / `dco-passed` → queue), including
YAML anchors, `and`, `or`, `not`, exact names, and `~=` regex conditions. It also fetches PR labels
and changed files so file-scoped Mergify rules select only applicable requirements. If Mergify uses
semantics that cannot be resolved to concrete current requirements, the snapshot remains
`required_checks_unknown=true` rather than guessing.

## Phase 3 — classify and fingerprint

Use:

```bash
python3 "$SKILL_DIR/scripts/loop_state.py" show --state "$PRLOOP_STATE_FILE"
```

Classify each PR as `clean`, `comments`, `ci`, `ci-running`, `both`, `draft`, or
`waiting-reviewer`. `loop_state.py update` compares the new snapshot fingerprints with the previous
ones and increments `noProgressRounds` automatically. A new head SHA without a reduction in blocking
items is **not** progress.

Do not spend the pass on `waiting-reviewer`; leave it for a low-frequency bridge renewal.

## Phase 4 — bounded repair

Read PR-head code with `gh api` at the exact head SHA. For changes, clone only the PR head repository
into a scratch worktree below the injected per-repo run directory:

```bash
WORK="$RUN_DIR/work/pr<N>"
```

Never reuse a shared checkout. Fetch the exact head branch/SHA before editing.

Thread handling:

| Situation | `dry-run` | `assisted` | `autonomous` |
|---|---|---|---|
| Clearly valid and fixable | record plan | fix + squash to one commit + force-push + English reply + resolve | same |
| Already fixed by a later commit | record evidence | English reply; resolve clear fixed threads | English reply; resolve |
| Valid but disputed | record rebuttal evidence | do not mutate | English rebuttal; do not resolve; mark `waiting-reviewer` |
| Bot suggestion on allowlist | record plan | may reply/resolve | may reply/resolve |
| Maintainer decision required | mark | mark `waiting-reviewer` | mark `waiting-reviewer` |

Reply only after a successful push and quote the new full head SHA:

```text
Fixed in <new_head_sha>.
```

For failing required checks, run:

```bash
python3 "$SKILL_DIR/scripts/find_ci_failures.py" \
  --snapshot "$RUN_DIR/pr-$N-snapshot.json" \
  --logs-dir "$RUN_DIR/ci-logs" \
  --output "$RUN_DIR/pr-$N-ci-findings.json"
```

Fix only known failures on the latest head. Do not guess while a required check is running. At round
end recheck CI. Running remains pending; failed may use the second push if the first was not used;
success is green for that head.

For Milvus `ci-v2/*` status contexts, `find_ci_failures.py` recognizes Jenkins URLs. If
`JENKINS_USER` and `JENKINS_TOKEN` are present, it fetches job metadata and console text into the
run-local `ci-logs/` directory and extracts bounded failure snippets. It never writes Jenkins
credentials into reports, logs, or GitHub comments.

If a failed required check is diagnosed as flaky, infrastructure-related, or otherwise unrelated to
the PR diff, rerun that exact check. If the diagnosis shows the PR caused the failure, fix the PR and
do not rerun CI.

For a GitHub Actions run:

```bash
python3 "$SKILL_DIR/scripts/rerun_failed_ci.py" \
  --provider github-actions \
  --check-name "<exact-required-check>" \
  --cause infra \
  --snapshot "$RUN_DIR/pr-$N-snapshot.json" \
  --state "$PRLOOP_STATE_FILE"
```

For a Milvus Jenkins status context:

```bash
python3 "$SKILL_DIR/scripts/rerun_failed_ci.py" \
  --provider jenkins \
  --check-name "<exact-required-check>" \
  --cause infra \
  --method pr-comment \
  --snapshot "$RUN_DIR/pr-$N-snapshot.json" \
  --state "$PRLOOP_STATE_FILE"
```

`--cause infra` must be based on the fetched failure logs, not guessed. It records the diagnosis in
loop state. The script selects only the named failed required check at the current head, records each
attempt, and refuses to rerun the same GitHub Actions run or Jenkins build for the same head.

For Milvus Jenkins checks, the default transport is the PR's advertised slash command. The script
reads the latest `[ci-v2-notice]` PR comment, maps the exact required check to an advertised
`/ci-rerun-*` command, and posts only that command (for example, `ci-v2/go-sdk` becomes
`/ci-rerun-gosdk`). Use `--method jenkins-api` only when PR slash commands are unavailable and the
bridge supplies Jenkins credentials. For a PR-caused failure, never invoke this script; repair the
PR under the bounded-commit rules instead.

Commit and push:

```bash
git fetch origin "<base_branch>"
git add -A
git reset --soft "$(git merge-base HEAD origin/<base_branch>)"
git commit -s -m "<concise subject>"
git push --force-with-lease=refs/heads/<head_branch>:<expected_old_sha> \
  origin HEAD:refs/heads/<head_branch>
NEW_HEAD=$(git rev-parse HEAD)
```

Use guarded mutations only:

```bash
python3 "$SKILL_DIR/scripts/resolve_thread.py" --help
```

The `scripts/resolve_thread.py` script must verify viewer permission, PR state, expected head SHA,
thread root body hash, and the trigger comment before posting or resolving. Resolution additionally
requires an explicit `--allow-resolve` invocation. Pass it after a clear fix is present on the
pushed single commit and repository configuration permits automatic resolution.
Never post a review-thread reply with `gh api` directly; `resolve_thread.py` is the only guarded
reply path and rejects non-ASCII/non-English replies.

## Phase 5 — re-review

For every PR that received a push, invoke the installed `pr-review` skill as an isolated read-only
review pass.

Because this pass processes only one PR, run at most one pr-review invocation. Never launch
concurrent nested review subagents. Before invoking, print a progress line with the PR number and
head SHA; after it returns, immediately persist the findings. If no progress/output is available,
do not wait silently—record the review as incomplete and emit `PRLOOP_STATUS: error`.

- `dry-run`: not applicable because there is no push.
- `assisted`: produce report findings; do not post online by default.
- `autonomous`: may post only if repository configuration permits.

Record findings as `review_findings` with the new head SHA. They are inputs for the next pass; do not
count self-generated repeated nits as progress.

## Phase 6 — report and protocol

Use `scripts/report.py` for the durable report. Keep the Feishu reply concise. Include one row per processed
PR:

```text
PR URL | mode | status | threads(actionable/total) | required CI(prev->now) | pushes | head SHA
```

Use `scripts/loop_state.py` for per-repo pass state and `scripts/cleanup_workspace.py` for safe
scratch cleanup.

State these explicitly:

1. discovered vs processed vs deferred PR count;
2. deferred reason (pass cap, CI running, waiting reviewer, deadline);
3. old/new head SHA and push count;
4. required-check source and unknown flag;
5. pr-review blocking finding trend.

Persist the pass snapshot and final protocol before emitting the Feishu reply:

```bash
python3 "$SKILL_DIR/scripts/loop_state.py" update \
  --state "$PRLOOP_STATE_FILE" \
  --snapshot "$RUN_DIR/pr-$N-snapshot.json" \
  --report "$RUN_DIR/final-protocol.txt"
```

`final-protocol.txt` must contain the exact protocol block below (and may also contain the concise
report). This is how the state file tracks round, status, and no-progress rounds.

The final message must contain the exact protocol block:

```text
PRLOOP_RUN_ID: <run-id>
PRLOOP_REPO: <owner/repo>
PRLOOP_MODE: <dry-run|assisted|autonomous>
PRLOOP_ROUND: <integer>
PRLOOP_WINDOW_END: <iso8601 or omitted for a manual pass>
PRLOOP_NO_PRS: <true|false>
PRLOOP_STATUS: <pending|waiting-reviewer|converged|needs-human|error>
```

Status meaning:

- `pending`: actionable work remains, or latest-head required CI is running/failed.
- `waiting-reviewer`: no safe autonomous action remains and a human decision/reply is required.
- `converged`: latest-head required CI is known-green, no actionable unresolved thread remains, and
  pr-review has produced no new blocking finding for the configured number of clean passes.
- `needs-human`: required checks are unknown, permissions are insufficient, no-progress limit is
  reached, or a non-retryable error exists.
- `error`: this pass failed; bridge may retry only within its configured retry limit and window.

Never emit a status line without actually completing the corresponding checks.

## Local validation

Run from the skill root:

```bash
./scripts/validate-skill.sh
python3 -m unittest discover -s tests
```
