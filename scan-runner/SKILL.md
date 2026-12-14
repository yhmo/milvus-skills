---
name: scan-runner
description: Scan active GitHub Actions jobs across repositories in the milvus-io and zilliztech organizations and report queued, requested, in-progress, waiting, or pending jobs, linking them to their pull requests. Archived repositories and blacklisted repositories are skipped. Use when the user invokes scan-runner or asks to find queued, requested, in-progress, waiting, or pending GitHub runners.
---

# Scan Runner

Run the bundled scanner:

```bash
bash scripts/scan_milvus_runners.sh
```

The script intentionally scans repositories one by one and can take several
minutes. Run it as a persistent process. If the command yields a session ID or
otherwise reports that it is still running, keep polling that same session
until the process exits. An output yield is not scan completion. Do not impose
a short external timeout, stop after a partial repository list, or parallelize
repository scans.

Resolve `scripts/` relative to this `SKILL.md`, not the current working directory. The script reports every active job without filtering by runner label, and skips archived repositories plus the blacklist in `scripts/skip_repos.txt` (one `owner/repo` per line, `#` comments allowed). Additional repos can be excluded via the `SCAN_RUNNER_SKIP_REPOS` env var (space-separated `owner/repo` names). When `SCAN_RUNNER_REPOS` is set to an explicit allowlist, the blacklist is not applied: exactly the listed repos are scanned.

Return the script's Markdown table without adding or removing columns. The columns are:

1. `URL`: GitHub Actions job URL.
2. `State`: current job state such as `in_progress`, `queued`, or `waiting`.
3. `PR`: pull request URL, or `-` when the workflow run is not associated with a pull request.

Preserve progress and warnings as diagnostics; do not mix them into the table. If authentication fails, report the script error and ask the user to authenticate `gh`.
