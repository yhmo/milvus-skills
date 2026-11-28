#!/usr/bin/env bash
set -euo pipefail

# opencode loads user-level skills from ~/.config/opencode/skills.
# To also register for Claude Code / Codex CLI, add their dirs
# (e.g. ~/.claude/skills, ~/.agents/skills) to the loop below.
for t in ~/.config/opencode/skills; do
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
