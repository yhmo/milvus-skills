#!/usr/bin/env python3
"""Deterministic file grouping for pr-review subagent fan-out.

Partitions the PR changed-file set into review groups by affinity — shared
directory, locale-bundle basenames (message_en.properties with
message_zh.properties), same-extension clusters, rename pairs, and identifiers
shared across diffs — while keeping every group within --max-tokens and
--max-files. The output is a partition of the full changed-file set, so each
file is assigned to exactly one group: nothing is missed and nothing is
reviewed twice.

Input is a JSON array shaped like the gh-api PR files response (each item may
carry filename, status, additions, deletions, previous_filename, patch).
Output is a JSON group manifest on stdout or --out.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
LOCALE_SUFFIX_RE = re.compile(r"_[a-z]{2}(?:[-_][A-Za-z0-9]+)?$")
COMMON_WORDS = {
    "the", "and", "for", "with", "from", "this", "that", "return", "def",
    "func", "class", "import", "from", "package", "var", "let", "const",
    "void", "int", "long", "public", "private", "static", "if", "else",
    "true", "false", "null", "none", "nil", "new", "when", "case", "try",
    "catch", "finally", "throw", "throws", "error", "err", "ok", "self",
    "name", "get", "set", "put", "add", "remove", "value", "size", "len",
}


def fetch_pr_files(owner: str, repo: str, pr: int) -> list:
    url = f"repos/{owner}/{repo}/pulls/{pr}/files"
    try:
        proc = subprocess.run(
            ["gh", "api", url, "--paginate"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise SystemExit("error: gh CLI not found")
    if proc.returncode != 0:
        raise SystemExit(
            f"error: gh api {url} failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: gh api {url} returned invalid JSON: {exc}")
    if not isinstance(data, list):
        raise SystemExit(f"error: gh api {url} did not return a JSON array")
    return data


def path_of(f: dict) -> str:
    return f.get("filename") or f.get("path")


def estimate_tokens(f: dict) -> int:
    patch = f.get("patch")
    if patch:
        return max(8, len(patch) // 4)
    added = int(f.get("additions", 0) or 0)
    deleted = int(f.get("deletions", 0) or 0)
    return max(8, (added + deleted) * 8)


def identifiers_from_patch(patch: str) -> set:
    if not patch:
        return set()
    found = set()
    for line in patch.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            found.update(TOKEN_RE.findall(line[1:]))
        elif line.startswith("-") and not line.startswith("---"):
            found.update(TOKEN_RE.findall(line[1:]))
    return {t for t in found if len(t) >= 2 and t not in COMMON_WORDS}


def locale_base(path: str) -> str:
    stem = Path(path).stem
    return LOCALE_SUFFIX_RE.sub("", stem)


def common_dir_depth(p1: str, p2: str) -> int:
    d1 = p1.split("/")[:-1]
    d2 = p2.split("/")[:-1]
    depth = 0
    for a, b in zip(d1, d2):
        if a != b:
            break
        depth += 1
    return depth


def build_edges(files: list):
    ids = {}
    for idx, f in enumerate(files):
        ids[idx] = {
            "path": path_of(f),
            "base": locale_base(path_of(f)),
            "ext": Path(path_of(f)).suffix.lower(),
            "prev": f.get("previous_filename"),
            "idents": identifiers_from_patch(f.get("patch")),
            "dir_depth": None,
        }

    edges = []
    n = len(files)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = ids[i], ids[j]
            score = 0
            reasons = []
            if a["prev"] == b["path"] or b["prev"] == a["path"]:
                score += 20
                reasons.append("rename-pair")
            if a["base"] and a["base"] == b["base"] and a["path"] != b["path"]:
                score += 12
                reasons.append("locale-bundle")
            depth = common_dir_depth(a["path"], b["path"])
            if depth:
                score += min(12, 4 * depth)
                reasons.append("shared-dir")
            if a["ext"] and a["ext"] == b["ext"]:
                score += 1
            shared = a["idents"] & b["idents"]
            if shared:
                score += min(6, len(shared))
                reasons.append("shared-identifiers")
            if score > 0:
                edges.append(
                    (score, sorted((a["path"], b["path"])), i, j, "; ".join(reasons))
                )
    edges.sort(key=lambda e: (-e[0], e[1]))
    return edges


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Partition changed files into affinity review groups"
    )
    parser.add_argument("--files", help="path to a saved gh-api PR files JSON array")
    parser.add_argument("--owner", help="repository owner (fetches via gh when --files absent)")
    parser.add_argument("--repo", help="repository name")
    parser.add_argument("--pr", type=int, help="PR number")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=80000,
        help="token budget per group (default 80000)",
    )
    parser.add_argument(
        "--max-files", type=int, default=12, help="max files per group (default 12)"
    )
    parser.add_argument(
        "--out",
        help="write the group manifest JSON to this path instead of stdout",
    )
    args = parser.parse_args()

    if args.files:
        try:
            files = json.loads(Path(args.files).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"error: cannot read files JSON {args.files}: {exc}")
        if not isinstance(files, list):
            raise SystemExit("error: --files must contain a JSON array")
    else:
        if not (args.owner and args.repo and args.pr):
            raise SystemExit("error: provide --files or the --owner/--repo/--pr triple")
        files = fetch_pr_files(args.owner, args.repo, args.pr)

    if not files:
        manifest = {
            "total_files": 0,
            "group_count": 0,
            "partition_complete": True,
            "groups": [],
        }
        text = json.dumps(manifest, indent=2, sort_keys=True)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return

    paths = [path_of(f) for f in files]
    tokens = [estimate_tokens(f) for f in files]
    edges = build_edges(files)

    parent = list(range(len(files)))
    group_size = {i: 1 for i in range(len(files))}
    group_tokens = {i: tokens[i] for i in range(len(files))}
    group_reasons = {i: [] for i in range(len(files))}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y, reason):
        rx, ry = find(x), find(y)
        if rx == ry:
            return
        if group_size[rx] + group_size[ry] > args.max_files:
            return
        if group_tokens[rx] + group_tokens[ry] > args.max_tokens:
            return
        if group_size[rx] < group_size[ry] or (
            group_size[rx] == group_size[ry] and rx > ry
        ):
            rx, ry = ry, rx
        parent[ry] = rx
        group_size[rx] += group_size[ry]
        group_tokens[rx] += group_tokens[ry]
        group_reasons[rx] = (group_reasons[rx] + group_reasons[ry] + [reason])[:4]

    for score, _pair, i, j, reason in edges:
        union(i, j, reason)

    roots = {}
    for idx in range(len(files)):
        r = find(idx)
        roots.setdefault(r, []).append(idx)

    groups = []
    gid = 1
    for r in sorted(roots, key=lambda r: sorted(paths[i] for i in roots[r])):
        members = sorted(roots[r], key=lambda i: paths[i])
        oversize = group_tokens[r] > args.max_tokens
        reasons = list(dict.fromkeys(group_reasons[r]))
        groups.append(
            {
                "id": gid,
                "label": ", ".join(paths[i] for i in members[:3])
                + (" +%d more" % (len(members) - 3) if len(members) > 3 else ""),
                "files": [paths[i] for i in members],
                "tokens": group_tokens[r],
                "oversize": oversize,
                "affinity": "; ".join(reasons) if reasons else "none",
            }
        )
        gid += 1

    manifest = {
        "generated_by": "group_files.py",
        "total_files": len(files),
        "total_tokens": sum(tokens),
        "budget_tokens": args.max_tokens,
        "max_files_per_group": args.max_files,
        "group_count": len(groups),
        "partition_complete": True,
        "groups": groups,
    }
    text = json.dumps(manifest, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


if __name__ == "__main__":
    main()
