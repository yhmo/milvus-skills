#!/usr/bin/env python3
"""Deterministic changed-file classification for pr-review.

Classifies every file in the PR changed-file set into a review category with
an explicit reason, and proposes a default ledger disposition, so file
selection does not depend on the reviewer remembering prose heuristics. This
replaces the ad-hoc "generated-file heuristic" with a reproducible decision
record.

Categories and suggested dispositions:
  source  (checked_clean)  normal source code
  test    (checked_clean)  test/spec/unit/integration code
  rename  (checked_clean)  status renamed; review both sides
  new     (checked_clean)  newly added text file
  deleted (checked_clean)  removed file; review the deleted content/base
  doc     (checked_clean)  documentation/example/tutorial text
  generated (structural)   generated/vendored output (pattern-matched)
  vendor  (structural)     under a vendored/third-party tree
  lock    (structural)     dependency lockfile
  binary  (structural)     binary file (extension-based; no text patch)
  patch_omitted (checked_clean)  GitHub omitted the text patch because the diff
            is too large or truncated; recover the exact content before review
  excluded (skipped)       matched an --exclude pattern
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".bmp", ".webp", ".avif",
    ".pdf", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar",
    ".jar", ".class", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a",
    ".obj", ".pyc", ".pyo", ".whl", ".woff", ".woff2", ".ttf", ".eot",
    ".otf", ".wasm", ".h5", ".npz", ".npy", ".caffemodel", ".onnx", ".pb",
    ".parquet", ".orc", ".arrow", ".proto.bin",
}

GENERATED_PATTERNS = [
    re.compile(r".*_pb2\.py$"),
    re.compile(r".*_pb2_grpc\.py$"),
    re.compile(r".*\.pyi$"),
    re.compile(r".*\.pb\.go$"),
    re.compile(r".*_pb\.go$"),
    re.compile(r".*mock_.*\.go$"),
    re.compile(r"internal/mocks/.*"),
    re.compile(r".*/gen/.*"),
    re.compile(r".*/generated/.*"),
    re.compile(r".*proto-json/.*\.ts$"),
    re.compile(r".*\.pb\.h$"),
    re.compile(r".*\.pb\.cc$"),
    re.compile(r".*\.grpc\.h$"),
]
VENDOR_PATTERNS = [
    re.compile(r"(^|/)vendor/.*"),
    re.compile(r"(^|/)third_party/.*"),
    re.compile(r"(^|/)3rdparty/.*"),
    re.compile(r"(^|/)\.venv/.*"),
    re.compile(r"(^|/)node_modules/.*"),
]
LOCKFILE_NAMES = {
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "Cargo.lock", "go.sum", "composer.lock", "Gemfile.lock", "poetry.lock",
    "Pipfile.lock", "uv.lock",
}
DOC_PATTERNS = [
    re.compile(r".*\.md$"),
    re.compile(r"(^|/)docs?/.*"),
    re.compile(r"(^|/)examples?/.*"),
    re.compile(r"(^|/)tutorials?/.*"),
]
TEST_DIR_SEGMENTS = {"test", "tests", "spec", "unit", "integration", "system"}
TEST_NAME_SUFFIXES = ("_test", ".test", "_spec", ".spec", "Test", "Tests", "Spec")


def is_test_path(path: str) -> bool:
    segments = path.split("/")
    if any(seg in TEST_DIR_SEGMENTS for seg in segments[:-1]):
        return True
    name = segments[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return any(stem.endswith(suffix) for suffix in TEST_NAME_SUFFIXES)


def fetch_pr_files(owner: str, repo: str, pr: int) -> list:
    url = f"repos/{owner}/{repo}/pulls/{pr}/files"
    try:
        proc = subprocess.run(
            ["gh", "api", url, "--paginate"], capture_output=True, text=True, check=False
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


def matches_any(patterns, path: str) -> bool:
    return any(p.match(path) for p in patterns)


def classify(path: str, file_: dict) -> tuple:
    """Return (category, reason, suggested_disposition)."""
    status = file_.get("status", "modified")
    name = Path(path).name

    if status == "renamed":
        return "rename", f"renamed from {file_.get('previous_filename')}", "checked_clean"
    if status == "removed":
        return "deleted", "file removed; review deleted content/base", "checked_clean"

    if matches_any(GENERATED_PATTERNS, path):
        return "generated", "generated-output pattern matched", "structural"
    if matches_any(VENDOR_PATTERNS, path):
        return "vendor", "vendored/third-party tree", "structural"
    if name in LOCKFILE_NAMES:
        return "lock", "dependency lockfile", "structural"
    if not file_.get("patch"):
        if Path(path).suffix.lower() in BINARY_EXTENSIONS:
            return "binary", "binary file: no text patch returned by GitHub", "structural"
        return "patch_omitted", (
            "GitHub returned no text patch (diff too large or truncated); "
            "recover the exact content before line-by-line review"
        ), "checked_clean"
    if matches_any(DOC_PATTERNS, path):
        return "doc", "documentation/example text", "checked_clean"
    if status == "added":
        return "new", "newly added text file", "checked_clean"
    if is_test_path(path):
        return "test", "test/spec path", "checked_clean"
    return "source", "normal source code", "checked_clean"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Classify changed files into review categories with reasons and suggested dispositions"
    )
    parser.add_argument("--files", help="path to a saved gh-api PR files JSON array")
    parser.add_argument("--owner")
    parser.add_argument("--repo")
    parser.add_argument("--pr", type=int)
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="comma-separated gitignore-style patterns to classify as excluded (repeatable)",
    )
    parser.add_argument("--out", help="write the selection JSON to this path")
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

    exclude_patterns = []
    for group in args.exclude:
        for pat in group.split(","):
            pat = pat.strip()
            if pat:
                exclude_patterns.append(re.compile(
                    r"(^|/)" + re.escape(pat).replace(r"\*\*", r".*").replace(r"\*", r"[^/]*") + r"$"
                ))

    results = []
    by_category = {}
    for file_ in sorted(files, key=lambda f: f.get("filename") or f.get("path")):
        path = file_.get("filename") or file_.get("path")
        if any(p.match(path) for p in exclude_patterns):
            results.append({
                "path": path, "status": file_.get("status"),
                "additions": file_.get("additions"), "deletions": file_.get("deletions"),
                "category": "excluded",
                "reason": "excluded by --exclude pattern",
                "suggested_disposition": "skipped",
            })
            by_category["excluded"] = by_category.get("excluded", 0) + 1
            continue
        category, reason, disposition = classify(path, file_)
        results.append({
            "path": path, "status": file_.get("status"),
            "additions": file_.get("additions"), "deletions": file_.get("deletions"),
            "category": category, "reason": reason,
            "suggested_disposition": disposition,
        })
        by_category[category] = by_category.get(category, 0) + 1

    manifest = {
        "generated_by": "select_files.py",
        "total_files": len(files),
        "summary": by_category,
        "files": results,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"classified {len(results)} files:")
    for category, count in sorted(by_category.items()):
        print(f"  {category}: {count}")
    if not args.out:
        print(json.dumps(manifest, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
