#!/usr/bin/env bash
set -euo pipefail

orgs_string="${SCAN_RUNNER_ORGS:-milvus-io zilliztech}"
per_page=100

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  cat <<'EOF'
Usage: scan_milvus_runners.sh

Scan queued and in-progress GitHub Actions jobs in milvus-io and zilliztech.
Archived repositories are skipped, as are repositories listed in
scripts/skip_repos.txt (or the SCAN_RUNNER_SKIP_REPOS env var). When
SCAN_RUNNER_REPOS is set explicitly, the blacklist is not applied.
EOF
  exit 0
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "error: gh is required" >&2
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "error: gh is not authenticated; run 'gh auth login'" >&2
  exit 1
fi

printf '| URL | State | PR |\n'
printf '|---|---|---|\n'

found=0

resolve_pr_url() {
  local repo="$1"
  local event="$2"
  local api_pr_url="$3"
  local head_owner="$4"
  local head_branch="$5"
  local pr_url="-"

  if [[ "${event}" != "pull_request" && "${event}" != "pull_request_target" ]]; then
    printf '%s\n' "${pr_url}"
    return
  fi

  if [[ "${api_pr_url}" != "-" ]]; then
    printf '%s\n' "${api_pr_url}" \
      | sed -e 's#^https://api.github.com/repos/#https://github.com/#' -e 's#/pulls/#/pull/#'
    return
  fi

  # GitHub sometimes returns an empty workflow_run.pull_requests array even for
  # pull_request runs. Resolve the PR from its exact fork owner and head branch.
  if [[ "${head_owner}" != "-" && "${head_branch}" != "-" ]]; then
    pr_url="$({
      gh api --method GET "/repos/${repo}/pulls" \
        -f state=all \
        -f head="${head_owner}:${head_branch}" \
        -f per_page="${per_page}" \
        --jq 'sort_by(if .state == "open" then 0 else 1 end) | .[0].html_url // empty' \
        </dev/null \
        2>/dev/null || true
    } | head -n 1)"
  fi

  printf '%s\n' "${pr_url:--}"
}

declare -a skip_repos=()
if [[ -n "${SCAN_RUNNER_SKIP_REPOS:-}" ]]; then
  read -r -a skip_repos <<< "${SCAN_RUNNER_SKIP_REPOS}"
fi
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
skip_file="${script_dir}/skip_repos.txt"
if [[ -f "${skip_file}" ]]; then
  while IFS= read -r line; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    skip_repos+=("${line}")
  done < "${skip_file}"
fi
skip_repos=($(printf '%s\n' "${skip_repos[@]}" | awk '!seen[$0]++' 2>/dev/null || true))

declare -a repositories=()
if [[ -n "${SCAN_RUNNER_REPOS:-}" ]]; then
  read -r -a repositories <<< "${SCAN_RUNNER_REPOS}"
  echo "Using explicit SCAN_RUNNER_REPOS; blacklist not applied; scanning ${#repositories[@]} repos." >&2
else
  for org in ${orgs_string}; do
    echo "Scanning repositories in ${org}..." >&2
    mapfile -t org_repositories < <(
      gh api --paginate "/orgs/${org}/repos?per_page=100&type=all" \
        --jq '.[] | select(.archived != true) | .full_name' 2>/dev/null || true
    )
    repositories+=("${org_repositories[@]}")
  done

  filtered_repositories=()
  for repo in "${repositories[@]}"; do
    [[ -z "${repo}" ]] && continue
    skipped=0
    for skip in "${skip_repos[@]}"; do
      if [[ "${repo}" == "${skip}" ]]; then
        skipped=1
        break
      fi
    done
    [[ ${skipped} -eq 0 ]] && filtered_repositories+=("${repo}")
  done
  repositories=("${filtered_repositories[@]}")
  echo "Skipping ${#skip_repos[@]} blacklisted repos; scanning ${#repositories[@]} repos." >&2
fi

for repo in "${repositories[@]}"; do
    [[ -z "${repo}" ]] && continue
    echo "Scanning ${repo}..." >&2

    mapfile -t runs < <(
      for state in queued requested in_progress waiting pending; do
        gh api --paginate "/repos/${repo}/actions/runs?status=${state}&per_page=${per_page}" \
          --jq '.workflow_runs[]? | [.id, .event, (.pull_requests[0].url // "-"), (.head_repository.owner.login // "-"), (.head_branch // "-")] | @tsv' \
          </dev/null 2>/dev/null || true
      done | awk '!seen[$0]++'
    )
    for run in "${runs[@]}"; do
      IFS=$'\t' read -r run_id event api_pr_url head_owner head_branch <<< "${run}"
      [[ -z "${run_id}" ]] && continue
      pr_url="$(resolve_pr_url "${repo}" "${event}" "${api_pr_url}" "${head_owner}" "${head_branch}")"

      mapfile -t jobs < <(
        gh api --paginate "/repos/${repo}/actions/runs/${run_id}/jobs?per_page=${per_page}" \
          --jq '.jobs[]? | [.status, .html_url] | @tsv' \
          </dev/null 2>/dev/null || true
      )
      for job in "${jobs[@]}"; do
        IFS=$'\t' read -r state job_url <<< "${job}"
        [[ -z "${job_url:-}" ]] && continue
        printf '| %s | %s | %s |\n' "${job_url}" "${state}" "${pr_url}"
        found=1
      done
    done
done

if [[ ${found} -eq 0 ]]; then
  echo "No visible active jobs found." >&2
fi
