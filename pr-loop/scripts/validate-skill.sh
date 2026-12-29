#!/usr/bin/env bash
set -euo pipefail

skill_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

required=(
  "SKILL.md"
  "agents/openai.yaml"
  "scripts/scan_own_prs.sh"
  "scripts/pr_state_snapshot.py"
  "scripts/find_ci_failures.py"
  "scripts/resolve_thread.py"
  "scripts/report.py"
  "scripts/rerun_failed_ci.py"
  "scripts/cleanup_workspace.py"
)

for path in "${required[@]}"; do
  if [[ ! -f "$skill_dir/$path" ]]; then
    echo "missing: $path" >&2
    exit 1
  fi
done

for script in "$skill_dir"/scripts/*.sh; do
  [[ -e "$script" ]] || continue
  if [[ ! -x "$script" ]]; then
    echo "error: script is not executable: $script" >&2
    exit 1
  fi
done

if ! grep -q '^---$' "$skill_dir/SKILL.md"; then
  echo "SKILL.md missing YAML frontmatter" >&2
  exit 1
fi

if ! grep -q '^name: pr-loop$' "$skill_dir/SKILL.md"; then
  echo "SKILL.md frontmatter name should be pr-loop" >&2
  exit 1
fi

for script in scan_own_prs pr_state_snapshot find_ci_failures resolve_thread report rerun_failed_ci cleanup_workspace loop_state prloop_mode; do
  if ! grep -F "scripts/$script" "$skill_dir/SKILL.md" >/dev/null; then
    echo "SKILL.md does not reference scripts/$script" >&2
    exit 1
  fi
done

for phrase in \
  "Signed-off-by" \
  "force-push" \
  "force-with-lease" \
  "English" \
  "dry-run" \
  "assisted" \
  "autonomous" \
  "PRLOOP_DEADLINE" \
  "PRLOOP_STATUS" \
  "ci-running" \
  "Phase 0" \
  "Phase 1" \
  "Phase 2" \
  "Phase 3" \
  "Phase 4" \
  "Phase 5" \
  "Phase 6"; do
  if ! grep -qiF "$phrase" "$skill_dir/SKILL.md"; then
    echo "SKILL.md is missing the '$phrase' rule/section" >&2
    exit 1
  fi
done

if grep -q '最多' "$skill_dir/SKILL.md"; then
  echo "SKILL.md contains a Chinese instruction; keep instructions in English" >&2
  exit 1
fi

for script in \
  "$skill_dir"/scripts/pr_state_snapshot.py \
  "$skill_dir"/scripts/find_ci_failures.py \
  "$skill_dir"/scripts/resolve_thread.py \
  "$skill_dir"/scripts/report.py \
  "$skill_dir"/scripts/cleanup_workspace.py; do
  if ! python3 -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$script" 2>/dev/null; then
    echo "syntax error: $script" >&2
    exit 1
  fi
done

echo "skill structure ok: $skill_dir"
