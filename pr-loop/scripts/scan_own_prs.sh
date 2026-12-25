#!/usr/bin/env bash
set -euo pipefail

# Phase 1 discovery: enumerate the authenticated user's open pull requests in
# exactly one OWNER/REPO and emit a candidates.tsv for the pr-loop skill.

output_file="-"
repo=""
author=""
per_page=100

usage() {
  echo "usage: $0 --repo OWNER/REPO [--author LOGIN] [--output FILE]" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      [[ $# -ge 2 ]] || { usage; exit 2; }
      repo="$2"
      shift 2
      ;;
    --author)
      [[ $# -ge 2 ]] || { usage; exit 2; }
      author="$2"
      shift 2
      ;;
    --output)
      [[ $# -ge 2 ]] || { usage; exit 2; }
      output_file="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage
      exit 2
      ;;
  esac
done

for command_name in gh python3; do
  command -v "${command_name}" >/dev/null 2>&1 || {
    echo "error: ${command_name} is required" >&2
    exit 1
  }
done
gh auth status >/dev/null 2>&1 || { echo "error: gh is not authenticated" >&2; exit 1; }

if [[ -z "${repo}" ]]; then
  echo "error: --repo OWNER/REPO is required" >&2
  usage
  exit 2
fi
if [[ ! "${repo}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "error: invalid --repo value: ${repo}" >&2
  usage
  exit 2
fi

if [[ -z "${author}" ]]; then
  author=$(gh api user --jq .login)
  [[ -n "${author}" ]] || { echo "error: could not resolve the authenticated login" >&2; exit 1; }
fi

work_dir=$(mktemp -d)
trap 'rm -rf "${work_dir}"' EXIT
open_file="${work_dir}/open.json"

read_json_array() {
  python3 - "$1" <<'PY'
import json
import sys
from pathlib import Path

decoder = json.JSONDecoder()
text = Path(sys.argv[1]).read_text(encoding="utf-8")
index = 0
values = []
while index < len(text):
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text):
        break
    value, index = decoder.raw_decode(text, index)
    if isinstance(value, list):
        values.extend(value)
    else:
        values.append(value)
print("\n".join(json.dumps(item, ensure_ascii=False) for item in values))
PY
}

if ! gh api --paginate \
  "/repos/${repo}/pulls?state=open&per_page=${per_page}" \
  >"${open_file}"; then
  echo "error: failed to list open pull requests in ${repo}" >&2
  exit 1
fi

filtered_file="${work_dir}/filtered.tsv"
printf 'pr_url\tnumber\ttitle\tauthor\thead_sha\trepo\tstate\tcreated_at\tdraft\n' >"${filtered_file}"
pr_count=0
while IFS= read -r pr; do
  [[ -n "${pr}" ]] || continue
  login=$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["user"]["login"])' <<<"${pr}")
  if [[ "${login}" != "${author}" ]]; then
    continue
  fi
  python3 - "${pr}" "${author}" "${filtered_file}" <<'PY'
import json
import sys

pr_text, author, output_path = sys.argv[1:]
pr = json.loads(pr_text)
head = pr.get("head") or {}
title = (pr.get("title") or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")
values = [
    pr["html_url"],
    str(pr["number"]),
    title,
    author,
    head.get("sha") or "",
    (pr.get("base") or {}).get("repo", {}).get("full_name") or "",
    pr.get("state") or "",
    pr.get("created_at") or "",
    str(bool(pr.get("draft"))),
]
with open(output_path, "a", encoding="utf-8") as output:
    output.write("\t".join(values) + "\n")
PY
  pr_count=$((pr_count + 1))
done < <(read_json_array "${open_file}")

if [[ "${output_file}" == "-" ]]; then
  cat "${filtered_file}"
else
  mkdir -p "$(dirname "${output_file}")"
  cp "${filtered_file}" "${output_file}"
fi

echo "Scanned ${repo} open PRs for author ${author}: ${pr_count} found." >&2
