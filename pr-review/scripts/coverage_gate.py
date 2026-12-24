#!/usr/bin/env python3
"""Coverage gate for pr-review.

Compares the reviewed-file set recorded in a run ledger against the
authoritative PR changed-file set fetched with `gh api`, and requires a
machine-checkable coverage disposition for every changed file.

Dispositions (JSON ledgers only):
  covered     = finding_added | checked_clean | structural
  not covered = skipped (requires reason) | failed (requires failure: budget|error|context)

A JSON ledger entry must carry a `disposition`. Plain-path and Markdown-table
ledgers are treated as legacy: path presence is checked but dispositions are
not enforced. Renames are resolved to the new path. When every covered entry
carries numeric additions/deletions, aggregate sums are also verified.

Exit status:
  0  gate closed (path set equal, all entries accounted for, no not-covered
     files unless --allow-not-covered, totals match when checked)
  1  gate not closed or an input/gh error occurred
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

COVERED = {"finding_added", "checked_clean", "structural"}
NOT_COVERED = {"skipped", "failed"}
FAILURE_KINDS = {"budget", "error", "context"}


def fetch_pr_files(owner: str, repo: str, pr: int) -> list:
    """Fetch the PR changed-file list via gh api (page-merging pagination)."""
    url = f"repos/{owner}/{repo}/pulls/{pr}/files"
    try:
        proc = subprocess.run(
            ["gh", "api", url, "--paginate"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise SystemExit(
            "error: gh CLI not found; pr-review requires gh before running coverage_gate.py"
        )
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


def load_ledger(path: Path):
    """Load the ledger into (entries, head_sha, legacy).

    Supported shapes:
      - JSON object with a "reviewed_files" array of entry objects
      - JSON array of entry objects or plain path strings
      - plain text file with one path per line
      - Markdown table ledgers (`| path | state | ... |` rows, header and
        `---|---` separator rows skipped)

    `legacy` is True for plain-path/Markdown ledgers and JSON arrays of plain
    path strings (path presence is checked, dispositions are not enforced).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"error: cannot read ledger {path}: {exc}")

    stripped = text.strip()
    if not stripped:
        return [], None, True

    parsed = None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None

    if parsed is None:
        raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        raw_lines = [ln for ln in raw_lines if not ln.startswith("#")]
        entries = [{"path": ln} for ln in raw_lines]
        entries = _parse_markdown_rows(entries)
        return entries, None, True

    if isinstance(parsed, dict):
        head_sha = parsed.get("head_sha")
        raw = parsed.get("reviewed_files")
        if raw is None:
            raise SystemExit(
                "error: ledger object has no \"reviewed_files\" array; "
                "see the pr-review SKILL.md ledger schema"
            )
    else:
        raw = parsed
        head_sha = None

    if not isinstance(raw, list):
        raise SystemExit("error: ledger reviewed_files is not a list")

    entries = []
    for item in raw:
        if isinstance(item, str):
            entries.append({"path": item})
        elif isinstance(item, dict) and isinstance(item.get("path"), str):
            entries.append(item)
        else:
            raise SystemExit(
                f"error: invalid ledger entry (expected path string or object): {item!r}"
            )
    legacy = all(not isinstance(item, dict) for item in raw)
    return entries, head_sha, legacy


def _parse_markdown_rows(entries: list) -> list:
    """Parse Markdown table ledger rows into path entries.

    A row like `| client/retry.go | reviewed |` contributes the first cell as
    the path. Header and `---|---` separator rows are skipped.
    """
    out = []
    for entry in entries:
        line = entry.get("path", "")
        if not line.startswith("|"):
            out.append(entry)
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells:
            continue
        first = cells[0]
        if not first or "--" in first or first.lower() in ("path", "file", "filename"):
            continue
        out.append({"path": first})
    return out


def changed_identity(file_: dict) -> str:
    """The reviewable identity of a changed file: its new path after any rename."""
    return file_.get("filename") or file_.get("path")


def entry_disposition_errors(entry: dict) -> list:
    """Return a list of disposition violations for a dict ledger entry."""
    errors = []
    disposition = entry.get("disposition")
    if disposition is None:
        errors.append(f"{entry.get('path')}: missing disposition")
        return errors
    if disposition not in COVERED | NOT_COVERED:
        errors.append(
            f"{entry.get('path')}: invalid disposition {disposition!r} "
            f"(expected {sorted(COVERED | NOT_COVERED)})"
        )
        return errors
    if disposition == "skipped" and not (entry.get("reason") or "").strip():
        errors.append(f"{entry.get('path')}: skipped disposition requires a reason")
    if disposition == "failed":
        failure = entry.get("failure")
        if failure not in FAILURE_KINDS:
            errors.append(
                f"{entry.get('path')}: failed disposition requires failure in "
                f"{sorted(FAILURE_KINDS)}"
            )
    return errors


def check(entries, files, check_totals: bool, allow_not_covered: bool, legacy: bool) -> bool:
    reviewed = {entry.get("path") for entry in entries}
    changed = {changed_identity(f) for f in files}

    missing = sorted(changed - reviewed)
    extra = sorted(reviewed - changed)

    dict_entries = [e for e in entries if isinstance(e, dict)]
    disposition_errors = []
    not_covered = []
    if legacy:
        print("note: legacy ledger (path-only); dispositions not enforced")
    else:
        for entry in dict_entries:
            disposition_errors.extend(entry_disposition_errors(entry))
            disposition = entry.get("disposition")
            if disposition in NOT_COVERED:
                reason = entry.get("reason") or entry.get("failure") or "no reason"
                not_covered.append((entry.get("path"), disposition, reason))

    totals_ok = True
    totals_note = None
    totals_skipped_note = None
    if check_totals:
        has_numeric = all(
            isinstance(entry.get("additions"), int) and isinstance(entry.get("deletions"), int)
            for entry in entries
        )
        if not has_numeric:
            missing_numeric = sum(
                1 for entry in entries
                if not (isinstance(entry.get("additions"), int)
                        and isinstance(entry.get("deletions"), int))
            )
            totals_skipped_note = (
                f"totals check skipped: {missing_numeric} ledger entry/entries "
                "lack numeric additions/deletions (expected for plain-path ledgers)"
            )
        else:
            led_a = sum(entry.get("additions", 0) for entry in entries)
            led_d = sum(entry.get("deletions", 0) for entry in entries)
            gh_a = sum(int(f.get("additions", 0) or 0) for f in files)
            gh_d = sum(int(f.get("deletions", 0) or 0) for f in files)
            if (led_a, led_d) != (gh_a, gh_d):
                totals_ok = False
                totals_note = (
                    f"ledger additions/deletions {led_a}/{led_d} != "
                    f"authoritative {gh_a}/{gh_d}"
                )

    covered = [
        entry.get("path") for entry in dict_entries
        if entry.get("disposition") in COVERED
    ]
    print(f"changed files (authoritative): {len(changed)}")
    print(f"ledger entries: {len(entries)} (covered {len(covered)}, not covered {len(not_covered)})")
    for path in missing:
        print(f"  MISSING (changed but not in ledger): {path}")
    for path in extra:
        print(f"  EXTRA (in ledger but not changed): {path}")
    for path, disposition, reason in not_covered:
        print(f"  NOT COVERED ({disposition}): {path} ({reason})")
    for err in disposition_errors:
        print(f"  DISPOSITION ERROR: {err}")
    if totals_note:
        print(f"  TOTALS MISMATCH: {totals_note}")
    if totals_skipped_note:
        print(f"note: {totals_skipped_note}")

    not_covered_ok = not not_covered or allow_not_covered
    if not_covered and allow_not_covered:
        print("note: --allow-not-covered set; not-covered files acknowledged")

    ok = (
        not missing
        and not extra
        and not disposition_errors
        and not_covered_ok
        and (totals_ok if check_totals else True)
    )
    if ok:
        print("coverage gate: closed")
    else:
        print("coverage gate: NOT CLOSED")
    return ok


def fetch_pr_head(owner: str, repo: str, pr: int) -> str:
    """Fetch the current PR head SHA via gh api."""
    url = f"repos/{owner}/{repo}/pulls/{pr}"
    try:
        proc = subprocess.run(
            ["gh", "api", url, "--jq", ".head.sha"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise SystemExit("error: gh CLI not found; pr-review requires gh before running coverage_gate.py")
    if proc.returncode != 0:
        raise SystemExit(f"error: gh api {url} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify a pr-review ledger covers the authoritative PR changed-file set with dispositions"
    )
    parser.add_argument("--owner", help="repository owner")
    parser.add_argument("--repo", help="repository name")
    parser.add_argument("--pr", type=int, help="PR number")
    parser.add_argument(
        "--files",
        help="path to a saved gh-api PR files JSON array (avoids a re-fetch)",
    )
    parser.add_argument("--ledger", required=True, help="path to the run ledger JSON")
    parser.add_argument(
        "--check-totals",
        action="store_true",
        help="verify aggregate additions/deletions when the ledger carries them",
    )
    parser.add_argument(
        "--allow-not-covered",
        action="store_true",
        help="close the gate despite skipped/failed files (use only for explicit scope-limited reviews)",
    )
    args = parser.parse_args()

    entries, ledger_head, legacy = load_ledger(Path(args.ledger))

    if args.files:
        try:
            files = json.loads(Path(args.files).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"error: cannot read files JSON {args.files}: {exc}")
        if not isinstance(files, list):
            raise SystemExit("error: --files must contain a JSON array")
    else:
        if not (args.owner and args.repo and args.pr):
            raise SystemExit(
                "error: provide --files or the --owner/--repo/--pr triple"
            )
        files = fetch_pr_files(args.owner, args.repo, args.pr)

    gate_ok = check(entries, files, args.check_totals, args.allow_not_covered, legacy)

    head_ok = True
    if ledger_head:
        if args.owner and args.repo and args.pr:
            current_head = fetch_pr_head(args.owner, args.repo, args.pr)
            if current_head != ledger_head:
                head_ok = False
                print(
                    f"STALE LEDGER: ledger records head {ledger_head[:12]} but the PR head "
                    f"is now {current_head[:12]}; refresh the PR head and rebuild the ledger "
                    "before closing the gate"
                )
            else:
                print(
                    f"head verified: ledger head {ledger_head[:12]} matches the current PR head"
                )
        else:
            print(
                f"note: ledger records head {ledger_head[:12]} but head verification "
                "requires --owner/--repo/--pr"
            )
    else:
        print("note: ledger records no head_sha; head verification skipped")

    raise SystemExit(0 if (gate_ok and head_ok) else 1)


if __name__ == "__main__":
    main()
