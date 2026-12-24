#!/usr/bin/env python3
"""Structured finding record manager for pr-review.

Maintains the candidate/final finding list as `findings.json` in the run
workspace so Steps 8-12 (candidate ingestion, confidence/severity/dedup,
thread dedupe, posting, final counts) operate on machine-readable records
instead of prose.

Schema (findings.json):
  {
    "run_dir": "...", "pr_url": "...", "head_sha": "...",
    "findings": [
      {
        "id": "f1", "path": "...", "line": 123, "end_line": null,
        "side": "RIGHT", "severity": "Medium", "shape": "question",
        "disposition": "non-blocking", "status": "candidate|posted|discarded",
        "source_step": 3, "post_url": null, "discard_reason": null,
        "body": "path line:123\\nMedium ---- ..."
      }
    ]
  }

Body shape is enforced: line 1 must be `<path> line:<N>` and line 2 must
start with `Malicious ----`/`High ----`/`Medium ----`/`Low ----`.
"""
import argparse
import json
import re
import sys
from pathlib import Path

SEVERITIES = {"Malicious", "High", "Medium", "Low"}
SHAPES = {"bug", "question", "suggestion"}
DISPOSITIONS = {"blocking", "non-blocking", "follow-up"}
STATUSES = {"candidate", "posted", "discarded"}
BODY_LINE_RE = re.compile(r"^(.+)\s+line:(\d+)$")


def _load(path: Path) -> dict:
    if not path.exists():
        return {"run_dir": None, "pr_url": None, "head_sha": None, "findings": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"error: cannot read findings.json {path}: {exc}")


def _save(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _find(data: dict, f_id: str) -> dict:
    for f in data.get("findings", []):
        if f.get("id") == f_id:
            return f
    raise SystemExit(f"error: no finding with id {f_id}")


def _validate_body(path: str, line: int, severity: str, body: str) -> list:
    errors = []
    lines = body.splitlines()
    if not lines:
        errors.append("body is empty")
        return errors
    m = BODY_LINE_RE.match(lines[0].strip())
    if not m or m.group(1) != path or int(m.group(2)) != line:
        errors.append(
            f"body line 1 must be '{path} line:{line}' (got {lines[0]!r})"
        )
    if not lines[1:]:
        errors.append("body has no second line")
        return errors
    if not lines[1].startswith(f"{severity} ----"):
        errors.append(f"body line 2 must start with '{severity} ----'")
    return errors


def _next_id(data: dict) -> str:
    nums = []
    for f in data.get("findings", []):
        f_id = f.get("id")
        if isinstance(f_id, str):
            m = re.fullmatch(r"f(\d+)", f_id)
            if m:
                nums.append(int(m.group(1)))
    return f"f{max(nums) + 1 if nums else 1}"


def cmd_init(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    if path.exists():
        raise SystemExit(f"error: findings.json already exists at {path}")
    data = {
        "run_dir": args.run_dir,
        "pr_url": args.pr_url,
        "head_sha": args.head_sha,
        "findings": [],
    }
    _save(path, data)
    print(f"initialized {path}")


def cmd_add(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    if args.severity not in SEVERITIES:
        raise SystemExit(f"error: severity must be one of {sorted(SEVERITIES)}")
    if args.shape not in SHAPES:
        raise SystemExit(f"error: shape must be one of {sorted(SHAPES)}")
    if args.disposition and args.disposition not in DISPOSITIONS:
        raise SystemExit(f"error: disposition must be one of {sorted(DISPOSITIONS)}")
    if args.body_file and args.body:
        raise SystemExit("error: provide only one of --body / --body-file")
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    elif args.body:
        body = args.body
    else:
        raise SystemExit("error: provide --body or --body-file")

    errors = _validate_body(args.path, args.line, args.severity, body)
    if errors and not args.force:
        for e in errors:
            print(f"  BODY ERROR: {e}")
        raise SystemExit("error: body fails the two-line shape (use --force to override)")

    dupes = [
        f for f in data.get("findings", [])
        if f.get("status") == "candidate"
        and f.get("path") == args.path
        and f.get("line") == args.line
        and f.get("severity") == args.severity
    ]
    if dupes and not args.force:
        raise SystemExit(
            f"error: duplicate candidate at {args.path}:{args.line} "
            f"({dupes[0]['id']}); use --force to add anyway"
        )

    f_id = _next_id(data)
    finding = {
        "id": f_id,
        "path": args.path,
        "line": args.line,
        "end_line": args.end_line,
        "side": args.side,
        "severity": args.severity,
        "shape": args.shape,
        "disposition": args.disposition,
        "status": "candidate",
        "source_step": args.step,
        "post_url": None,
        "discard_reason": None,
        "body": body,
    }
    data.setdefault("findings", []).append(finding)
    _save(path, data)
    print(f"added {f_id} {args.severity} {args.path}:{args.line} (candidate)")


def cmd_list(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    findings = data.get("findings", [])
    if not findings:
        print("no findings")
        return
    by_status = {}
    for f in findings:
        by_status.setdefault(f.get("status"), []).append(f)
    for status in ("candidate", "posted", "discarded"):
        items = by_status.get(status, [])
        if not items:
            continue
        print(f"{status} ({len(items)}):")
        for f in sorted(items, key=lambda x: (x.get("path"), x.get("line") or 0)):
            url = f.get("post_url") or ""
            print(f"  {f['id']} {f.get('severity')} {f.get('path')}:{f.get('line')} "
                  f"shape={f.get('shape')} disp={f.get('disposition')} {url}")
    print(f"total {len(findings)} ({len(by_status.get('posted', []))} posted, "
          f"{len(by_status.get('discarded', []))} discarded, "
          f"{len(by_status.get('candidate', []))} candidate)")


def cmd_validate(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    errors = []
    seen = {}
    for f in data.get("findings", []):
        f_id = f.get("id")
        if f_id in seen:
            errors.append(f"duplicate id {f_id}")
        seen[f_id] = True
        if f.get("severity") not in SEVERITIES:
            errors.append(f"{f_id}: invalid severity {f.get('severity')!r}")
        if f.get("shape") not in SHAPES:
            errors.append(f"{f_id}: invalid shape {f.get('shape')!r}")
        if f.get("status") not in STATUSES:
            errors.append(f"{f_id}: invalid status {f.get('status')!r}")
        if f.get("status") == "posted" and not f.get("post_url"):
            errors.append(f"{f_id}: posted finding missing post_url")
        if f.get("status") == "discarded" and not f.get("discard_reason"):
            errors.append(f"{f_id}: discarded finding missing discard_reason")
        for e in _validate_body(f.get("path"), f.get("line"), f.get("severity"), f.get("body")):
            errors.append(f"{f_id}: {e}")
    for e in errors:
        print(f"  VALIDATION ERROR: {e}")
    if errors:
        raise SystemExit(1)
    print(f"findings.json valid ({len(data.get('findings', []))} findings)")


def cmd_dedup(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    seen = {}
    removed = 0
    for f in data.get("findings", []):
        if f.get("status") != "candidate":
            continue
        key = (f.get("path"), f.get("line"), f.get("severity"))
        if key in seen:
            f["status"] = "discarded"
            f["discard_reason"] = f"merged into {seen[key]}"
            removed += 1
        else:
            seen[key] = f["id"]
    _save(path, data)
    print(f"dedup: {removed} candidate(s) merged into their duplicates")


def cmd_post(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    f = _find(data, args.id)
    f["status"] = "posted"
    f["post_url"] = args.url
    _save(path, data)
    print(f"posted {args.id} -> {args.url}")


def cmd_discard(args) -> None:
    path = Path(args.run_dir) / "findings.json"
    data = _load(path)
    f = _find(data, args.id)
    f["status"] = "discarded"
    f["discard_reason"] = args.reason
    _save(path, data)
    print(f"discarded {args.id} ({args.reason})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage the pr-review structured finding record (findings.json)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create findings.json in the run workspace")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--pr-url", required=True)
    p.add_argument("--head-sha", required=True)
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("add", help="add a candidate finding (validates shape and duplicates)")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--path", required=True)
    p.add_argument("--line", type=int, required=True)
    p.add_argument("--end-line", type=int)
    p.add_argument("--side", default="RIGHT")
    p.add_argument("--severity", required=True)
    p.add_argument("--shape", required=True, choices=sorted(SHAPES))
    p.add_argument("--disposition", choices=sorted(DISPOSITIONS))
    p.add_argument("--body")
    p.add_argument("--body-file")
    p.add_argument("--step", type=int, default=3)
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_add)

    p = sub.add_parser("list", help="list findings grouped by status")
    p.add_argument("--run-dir", required=True)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("validate", help="validate findings.json schema and body shape")
    p.add_argument("--run-dir", required=True)
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("dedup", help="merge candidate duplicates by path/line/severity")
    p.add_argument("--run-dir", required=True)
    p.set_defaults(fn=cmd_dedup)

    p = sub.add_parser("post", help="record a posted finding with its html_url")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--url", required=True)
    p.set_defaults(fn=cmd_post)

    p = sub.add_parser("discard", help="record a discarded finding with a reason")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(fn=cmd_discard)

    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
