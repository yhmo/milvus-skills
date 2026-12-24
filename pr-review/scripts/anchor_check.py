#!/usr/bin/env python3
"""Anchor positioning check for pr-review.

Validates an inline-comment anchor against the PR diff and the head file
content. The script:
  1. parses the unified patch (--patch) to determine which new-side line
     numbers are attachable for an inline comment (added lines, with context
     lines reported separately);
  2. checks whether the claimed line is attachable (diff_ok);
  3. re-locates the finding's target snippet (--snippet / --snippet-file)
     against the head file content (--file) and reports the best match line,
     so position drift is detected instead of posting a mispositioned comment.

Output is JSON on stdout. Exit status is 0 by default; with --strict it is 1
when the snippet cannot be re-located or the claimed line is not attachable.
"""
import argparse
import json
import re
import sys
from pathlib import Path

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_patch(patch_text: str):
    """Return (attachable, context, all_new, removed, all_old).

    New-side sets: attachable (added lines), context (context lines),
    all_new (every line present on the new side). Old-side sets: removed
    (deleted lines, the LEFT-side attachable lines) and all_old (every line
    present on the old side). Line numbers are 1-indexed per side.
    """
    attachable = set()
    context = set()
    all_new = set()
    removed = set()
    all_old = set()
    new_line = None
    old_line = None
    for line in patch_text.splitlines():
        m = HUNK_RE.match(line)
        if m:
            old_line = int(m.group(1))
            new_line = int(m.group(3))
            continue
        if new_line is None or old_line is None:
            continue
        if line.startswith("+"):
            if not line.startswith("+++"):
                attachable.add(new_line)
                all_new.add(new_line)
                new_line += 1
        elif line.startswith("-"):
            if not line.startswith("---"):
                removed.add(old_line)
                all_old.add(old_line)
                old_line += 1
        elif line.startswith(" "):
            context.add(new_line)
            all_new.add(new_line)
            all_old.add(old_line)
            new_line += 1
            old_line += 1
    return attachable, context, all_new, removed, all_old


def normalize(line: str) -> str:
    return " ".join(line.strip().split()).lower()


def load_lines(path_or_text, is_path: bool):
    if is_path:
        return Path(path_or_text).read_text(encoding="utf-8").splitlines()
    return path_or_text.splitlines()


def find_best_match(snippet_norm, file_norm, claimed_idx, max_runs=200):
    """Return (start_1idx, end_1idx, score, matched, total).

    end_1idx is the 1-indexed last line actually matched by the snippet
    (start_1idx when nothing matched), never a scanning position, so partial
    matches cannot report a range that runs off the file and full matches are
    not shortened by an off-by-one.
    """
    n = len(snippet_norm)
    if n == 0:
        return None
    first = snippet_norm[0]

    exact = [i for i, ln in enumerate(file_norm) if ln == first]
    loose = [i for i, ln in enumerate(file_norm) if first and first in ln]
    candidates = exact if exact else loose
    if claimed_idx is not None:
        candidates.sort(key=lambda i: abs(i - claimed_idx))
    candidates = candidates[:max_runs]

    best = None
    for start in candidates:
        f = start
        matched = 0
        last_match = start
        for sline in snippet_norm:
            while f < len(file_norm) and file_norm[f] != sline:
                f += 1
            if f >= len(file_norm):
                break
            matched += 1
            last_match = f
            f += 1
        score = matched / n
        distance = abs(start - claimed_idx) if claimed_idx is not None else 0
        if best is None or (score, -distance) > best[0]:
            best = ((score, -distance), start, last_match, matched)
    if best is None:
        return None
    (_key, start, last_match, matched) = best
    score = _key[0]
    return start + 1, last_match + 1, score, matched, n


def nearest_attachable(claimed, attachable, context):
    pool = sorted(attachable) or sorted(context)
    if not pool:
        return None
    return min(pool, key=lambda ln: abs(ln - (claimed or 0)))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate and re-locate a pr-review inline-comment anchor"
    )
    parser.add_argument("--file", help="path to the head file content (new side)")
    parser.add_argument("--patch", help="path to the PR patch (unified diff) for the file")
    parser.add_argument("--line", type=int, help="claimed start line (1-indexed)")
    parser.add_argument("--end-line", type=int, help="claimed end line (1-indexed)")
    parser.add_argument("--snippet", help="the finding's target snippet as inline text")
    parser.add_argument(
        "--snippet-file", help="path to a file holding the finding's target snippet"
    )
    parser.add_argument("--threshold", type=float, default=0.5, help="match-score threshold")
    parser.add_argument(
        "--side",
        choices=["RIGHT", "LEFT"],
        default="RIGHT",
        help="comment side; LEFT validates the claimed line against old-side (removed) lines",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when not anchored or not attachable to the diff",
    )
    args = parser.parse_args()

    if not args.snippet and not args.snippet_file:
        raise SystemExit("error: provide --snippet or --snippet-file")
    if args.snippet and args.snippet_file:
        raise SystemExit("error: provide only one of --snippet / --snippet-file")

    snippet_lines = load_lines(args.snippet if args.snippet else args.snippet_file,
                               is_path=bool(args.snippet_file))
    snippet_norm = [normalize(ln) for ln in snippet_lines if ln.strip()]
    n = len(snippet_norm)

    file_lines = load_lines(args.file, is_path=True) if args.file else []
    file_norm = [normalize(ln) for ln in file_lines]

    attachable, context, all_new, removed, all_old = set(), set(), set(), set(), set()
    if args.patch:
        patch_text = Path(args.patch).read_text(encoding="utf-8")
        attachable, context, all_new, removed, all_old = parse_patch(patch_text)

    left = args.side == "LEFT"
    attach_pool = removed if left else attachable
    context_pool = all_old if left else context
    line_pool = all_old if left else all_new

    claimed = args.line
    claimed_idx = claimed - 1 if claimed else None
    diff_ok = (claimed in line_pool) if args.patch and claimed is not None else None

    result = {
        "path": args.file,
        "side": args.side,
        "claimed_line": claimed,
        "claimed_end_line": args.end_line,
        "diff_ok": diff_ok,
        "attachable": sorted(attach_pool),
        "context_lines": sorted(context_pool),
    }

    if n == 0:
        result["status"] = "no_snippet"
        result["confidence"] = 0.0
    elif not file_norm:
        result["status"] = "no_file_content"
        result["confidence"] = 0.0
    else:
        match = find_best_match(snippet_norm, file_norm, claimed_idx)
        if match is None:
            result["status"] = "not_found"
            result["confidence"] = 0.0
            result["best_line"] = None
            result["suggested_start"] = None
            result["suggested_end"] = None
        else:
            best_line, end_line, score, matched, total = match
            result["best_line"] = best_line
            result["suggested_start"] = best_line
            result["suggested_end"] = max(end_line, best_line)
            result["confidence"] = round(score, 3)
            result["matched_lines"] = matched
            result["snippet_lines"] = total
            if claimed_idx is not None and best_line == claimed:
                result["status"] = "anchored"
            else:
                result["status"] = "drifted"
                result["delta"] = (
                    best_line - claimed if claimed is not None else None
                )

    if not diff_ok and args.patch and claimed is not None:
        result["nearest_attachable"] = nearest_attachable(claimed, attach_pool, context_pool)

    print(json.dumps(result, indent=2, sort_keys=True))

    if args.strict:
        bad = result.get("status") not in ("anchored",)
        if args.patch and result.get("diff_ok") is False:
            bad = True
        if bad:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
