---
name: milvus
description: Analyze and modify the `milvus-io/milvus` server repository, whose preferred local checkout is typically `$HOME/work/git-go/milvus`. Use for Milvus architecture and API tracing, coordinator/node behavior, Go/C++/Rust implementation work, streaming/WAL changes, observability, error handling, configuration, protobuf or mock generation, build and test workflows, debugging, behavioral verification, and repository-consistent review or release preparation. Also use for Milvus PR handling and CI failure diagnosis, including reading the `ci-v2/*` Jenkins build logs at jenkins-milvus-ci.milvus.io via the `JENKINS_USER`/`JENKINS_TOKEN` environment variables. Do not use for standalone Milvus SDK repositories such as PyMilvus or milvus-sdk-* when a dedicated SDK skill applies.
---

# Milvus Server

Work from repository evidence. Treat this skill as a workflow and navigation layer, not as a substitute for the checkout's current `AGENTS.md`, documentation, source, or CI configuration.

## Repository

- This skill is for the `milvus-io/milvus` repository.
- Resolve the repository with the bundled helper before relying on a path:

  ```bash
  python3 "$SKILL_DIR/scripts/resolve_repo.py"
  ```

  The helper prefers a matching repository at the current cwd, then checks preset
  locations (`$HOME/work/git-go`, `$HOME/work`, a cwd child/sibling, and the
  temporary area). If none is valid, it automatically clones
  `milvus-io/milvus` to
  `${TMPDIR:-/tmp}/milvus-skills/milvus` with remote `source`. The automatic
  clone is depth-1 by default; pass `--full` only when complete history is
  required. `--branch` accepts a branch or tag and guarantees the returned checkout is on
  that ref: a fresh clone checks the ref out directly, and an existing checkout
  is fetched (depth 1) and switched automatically — no manual fetch/checkout
  step. Switching is refused while the worktree is dirty; commit, stash, or
  clean first. Use the returned `path`, `upstream_remote`, `ref_type`, and
  `ref_action`; pass `--no-clone` when network access must not be used.
  Confirm the returned checkout with `git rev-parse --show-toplevel` and
  `git remote -v` before relying on it.
- **Version branch model**: `master` is the 3.1 feature-development line (unreleased); `3.0` and `2.6` are the current released maintenance lines. The branches differ in Go module versions (`pkg/v3`+`client/v3` on `master`/`3.0` vs `pkg/v2`+`client/v2` on `2.6`), package layout, documentation, and Makefile targets. See [references/branch-differences.md](references/branch-differences.md) for the full comparison.
- **Branch overlay**: the other references describe the `master` baseline. If `git branch --show-current` returns `3.0` or `2.6`, you MUST read [references/branch-differences.md](references/branch-differences.md) before applying any knowledge from the baseline references. On maintenance branches, these baseline items do **not** exist:
  `master` only: `internal/dataview/` · `internal/featureusage/` · `internal/metacache/` · `internal/views/` · pyudf function chain and its Makefile targets · `make generate-segcore-codes` · `docs/agent_guides/` (observability/storage/streaming-system) · `AGENTS.md` / `CLAUDE.md` · `examples/`.
  `3.0` additionally has `internal/agg/` and `internal/snapshotio/` which `2.6` lacks; `2.6` uses `/v2` Go module paths throughout.
- **Stale-working-tree guard**: the checked-out branch (even after `git fetch`) may be old while fetched upstream refs are current. For analysis and tracing, prefer reading source pinned to the relevant upstream branch — `git show refs/remotes/[remote]/[branch]:[path]` and `git ls-tree -r --name-only refs/remotes/[remote]/[branch] [dir]` — where `[remote]` is the remote that points at the native repo (milvus-io or zilliztech), whether it is named `source` or `origin`; confirm it with `git remote -v`, and check the branch set with `git branch --show-current`. Fetch the native remote first when freshness matters (`git fetch [remote]`), because remote-tracking refs can themselves be stale. Before editing, make sure the working tree is on the intended branch and in sync; never edit blindly on an old branch.

## Start every task

1. Locate and verify the repository root using the repository guidance above, then keep shell commands rooted there unless a module-specific command requires another directory.
2. Read every applicable `AGENTS.md` from the root to the files in scope before explaining or editing code.
3. Inspect `git status --short`; preserve unrelated user changes and generated artifacts.
4. Classify the request as explanation, diagnosis, targeted change, design/cross-component change, generation, or verification. Do not implement a fix for a diagnosis-only request.
5. Read the relevant one-level references:
   - Architecture and trace routes: [references/architecture.md](references/architecture.md)
   - Change constraints and behavioral verification: [references/change-rules.md](references/change-rules.md)
   - Build, test, lint, and generation commands: [references/build-and-test.md](references/build-and-test.md)
   - Branch differences (2.6 vs 3.0 vs master): [references/branch-differences.md](references/branch-differences.md)
   - Pinned Knowhere/Cardinal, milvus-common, and milvus-storage versions: [references/dependency-versions.md](references/dependency-versions.md)

Run `scripts/repo-context.sh` when a quick current-checkout snapshot would help. Execute it from any directory inside the Milvus checkout.

When the user wants to run the locally built server, follow the step-by-step
procedure in [references/build-and-test.md](references/build-and-test.md) →
"Run the built binary as a standalone server (embedded etcd + local storage)".
It covers the `make milvus` prerequisite, the `embedEtcd.yaml`, the env vars
(`MILVUSCONF` must point at a **complete** config dir, `DEPLOY_MODE=STANDALONE`
is required, `ETCD_USE_EMBED`, `COMMON_STORAGETYPE=local`,
`LD_LIBRARY_PATH=.../internal/core/output/lib/`), the `--run-with-subprocess`
flag, the health check on `:9091`, and the pitfalls (a partial `MILVUSCONF`
dir missing `glog.conf` exits ~5s after start, missing embedEtcd.yaml, stale
`/tmp/milvus` data dirs, a Docker `milvus-standalone` squatting on the ports).

## Investigate before acting

1. Find symbols and files with `rg` or `rg --files`; do not infer current paths from this skill.
2. Trace the behavior end to end across its actual boundaries: public/protobuf API, Proxy, coordinator, node, storage/WAL or segcore, response/error projection, tests, and metrics as applicable.
3. Read both callers and callees. Include retry loops, caches, async callbacks, recovery paths, and generated boundaries when they can change the result.
4. For a documented subsystem, follow the checkout's mandatory sequence exactly: read the top-level guide, read all required sub-documents, read their Key Packages, then cross-check documentation against source. For design or cross-component work, read every subsystem sub-document. Stop and ask the user if subsystem docs and source contradict each other.
5. Before tracing behavior into Knowhere, Cardinal, milvus-common, or milvus-storage, resolve their exact pins from the Milvus ref under review with [references/dependency-versions.md](references/dependency-versions.md). Read the related repository at that resolved ref, not merely at its preferred checkout or current development branch.
6. Base conclusions on documentation plus source. Cite concrete paths and distinguish verified behavior from inference.

## Implement changes

- Make the smallest coherent change that preserves component boundaries and established patterns.
- Respect Go module ownership. In particular, run dependency operations for `pkg/` from `pkg/`, for `client/` from `client/`, and for `tests/go_client/` from `tests/go_client/`. Verify the current module path and major version from each `go.mod`.
- Read the repository error-handling guide and casebook before originating, wrapping, or classifying errors. Preserve typed codes and retry semantics deliberately.
- Read the observability guide before changing logs, metrics, or traces. Use the logging package and context policy required by the checkout.
- Never hand-edit generated protobuf or mock files. Change their source and use the repository generator target.
- Keep configuration in the established paramtable/config pipeline and verify the current module import path from source.
- Do not commit, push, publish, start external services, or run destructive integration workflows unless the user authorizes that action.
- When committing, use `git commit -sm '<message>'` so the committer's email address is recorded; every commit in this repository must carry a Signed-off-by trailer.
- When creating a pull request, ensure each PR contains exactly one commit.

## PR CI failure diagnosis

The `ci-v2/*` checks (e.g. `ci-v2/build-ut-cov`, `ci-v2/go-sdk`, `ci-v2/e2e-default`) run on the **Jenkins** instance at `jenkins-milvus-ci.milvus.io`, not on GitHub Actions. `gh` only reports the check status and a link to the Jenkins job; it cannot show the logs.

- Resolve the failing job URL with `gh pr checks <PR> --repo milvus-io/milvus`; the `ci-v2/*` rows link to `https://jenkins-milvus-ci.milvus.io/job/MILVUS-CI-V2-PR-PIPELINES/job/<pipeline>/<build-num>/`.
- Authenticate using the local environment variables `JENKINS_USER` and `JENKINS_TOKEN` (set in `~/.zshrc`, chmod 600; the token is a 34-char Jenkins API token, not the login password). Verify access first with `/whoAmI/api/json`; an HTTP 200 with `"authenticated":true` means the credentials work.
- Read job metadata (result, duration, timestamp, description) with:
  `curl -u "$JENKINS_USER:$JENKINS_TOKEN" "<job-url>/api/json?tree=number,result,duration,estimatedDuration,timestamp,description,building,url"`
- Read the full console log with:
  `curl -u "$JENKINS_USER:$JENKINS_TOKEN" "<job-url>/consoleText"`
- For pipeline stages, query the step flow: `<job-url>/wfapi/describe` (and per-step log URLs from its `stages[].steps[]`), falling back to `consoleText` if unavailable.
- Never echo the token into command history, commit it to a repo, or write it into workspace files.

## Verify and report

1. Run the narrowest relevant tests first, with the mandatory Milvus Go test tags and gcflags. Expand according to the affected boundary and risk.
2. For behavioral work, audit construction and rewrite sites across the repository, trace each real failure mode to its consumer, and adversarially check untested paths. Passing success-path tests alone is insufficient.
3. Run formatting, lint, generated-file guards, module-wide tests, C++ tests, or integration tests when the contract touched requires them; use [references/build-and-test.md](references/build-and-test.md).
4. Report the outcome first, then changed files, verification performed, and any unverified claims or remaining risks. Never claim a behavior was achieved unless its relevant failure modes were traced or fault-injected end to end.

## Evaluation prompts

Should trigger:

- "Trace how a search request flows through Milvus."
- "Fix this QueryCoord scheduling bug and add tests."
- "Add a WAL message type and update streaming behavior."
- "Classify this segcore error correctly at the Go boundary."
- "How do I build or test the Milvus server?"
- "Review this Milvus change for retry and error-code propagation."

Should not trigger:

- "Add an API to PyMilvus."
- "Prepare a release of milvus-sdk-java."
- "Explain vector databases without using the Milvus repository."
