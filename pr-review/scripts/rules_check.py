#!/usr/bin/env python3
"""Deterministic per-file review-rule resolution for pr-review.

Resolves which review rules apply to a changed file by matching path globs
against the rule set, mirroring OCR's rule engine. Rule precedence:
  1. --rules <file> (explicit override)
  2. references/rules/<repo-name>.json (repository-specific)
  3. references/rules/default.json (built-in system rules)

Glob syntax supports `*`, `**`, and `{a,b}` brace alternation. Output groups
rules per file so a sub-agent or the host reviewer gets the same rules the
engine would have selected.
"""
import argparse
import json
import re
import sys
from pathlib import Path

RULE_DIR = Path(__file__).resolve().parent.parent / "references" / "rules"


def _brace_expand(pattern: str) -> list:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    alternatives = m.group(1).split(",")
    out = []
    for alt in alternatives:
        out.extend(_brace_expand(pattern[:m.start()] + alt + pattern[m.end():]))
    return out


def glob_matches(pattern: str, path: str) -> bool:
    return any(Path(path).match(expanded) for expanded in _brace_expand(pattern))


def load_rule_sets(repo: str | None, explicit: str | None):
    """Return (system_rules, override_rules).

    system_rules always come from references/rules/default.json. override_rules
    come from --rules (highest precedence) or references/rules/<repo-name>.json,
    or are empty when only the system set applies.
    """
    def _load_json(path):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"error: cannot read rules {path}: {exc}")
        return data.get("rules", data if isinstance(data, list) else [])

    default_file = RULE_DIR / "default.json"
    if not default_file.exists():
        raise SystemExit(f"error: no rules found; expected {default_file}")
    system = _load_json(default_file)

    if explicit:
        return system, _load_json(explicit)
    if repo and "/" in repo:
        repo_file = RULE_DIR / f"{repo.split('/')[1]}.json"
        if repo_file.exists():
            return system, _load_json(repo_file)
    return system, []


def matches(rule: dict, path: str) -> bool:
    patterns = rule.get("path")
    if isinstance(patterns, str):
        patterns = [patterns]
    return any(glob_matches(p, path) for p in patterns)


def resolve(system: list, override: list, path: str) -> list:
    matched_system = [r for r in system if matches(r, path)]
    matched_override = [r for r in override if matches(r, path)]
    merge_system = any(r.get("merge_system_rule") for r in matched_override)

    out = []
    for r in matched_override:
        out.append({
            "rule": r.get("rule"),
            "merge_system_rule": r.get("merge_system_rule", False),
            "source": "override",
        })
    if merge_system:
        seen = {r.get("rule") for r in matched_override}
        for r in matched_system:
            if r.get("rule") not in seen:
                out.append({
                    "rule": r.get("rule"),
                    "merge_system_rule": True,
                    "source": "system",
                })
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Resolve review rules for changed files"
    )
    parser.add_argument("--repo", help="owner/repo, selects references/rules/<name>.json")
    parser.add_argument("--rules", help="explicit rules JSON (overrides repo/default)")
    parser.add_argument("--path", action="append", required=True, help="changed file path (repeatable)")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    args = parser.parse_args()

    system, override = load_rule_sets(args.repo, args.rules)
    per_file = {}
    for path in sorted(args.path):
        per_file[path] = resolve(system, override, path)

    if args.format == "json":
        print(json.dumps({"repo": args.repo, "files": per_file}, indent=2, sort_keys=True))
        return

    for path, matched in per_file.items():
        print(f"{path}:")
        if not matched:
            print("  (no specific rules; system defaults apply)")
        for m in matched:
            tag = " (merged system)" if m["source"] == "system" else (" +system" if m["merge_system_rule"] else "")
            print(f"  - {m['rule']}{tag}")


if __name__ == "__main__":
    main()
