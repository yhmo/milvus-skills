#!/usr/bin/env bash
set -euo pipefail

# Register skills for all three agents. Each entry is the user-level
# skills directory that the agent actually reads:
#   opencode    -> ~/.config/opencode/skills
#   Claude Code -> ~/.claude/skills
#   Codex CLI   -> ~/.agents/skills  (~/.codex/skills is deprecated)
for t in ~/.config/opencode/skills ~/.claude/skills ~/.agents/skills; do
  mkdir -p "$t"
  for d in "$PWD"/*/; do
    case "$(basename "$d")" in
      .git) continue ;;
    esac
    target="$t/$(basename "$d")"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
      echo "skip $target: existing real directory, remove it first" >&2
      continue
    fi
    ln -sfn "$d" "$target"
    echo "linked $d -> $target"
  done
done
