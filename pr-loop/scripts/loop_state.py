#!/usr/bin/env python3
"""Persist and evaluate pr-loop v3 run state for one repository."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATUSES = {"pending", "waiting-reviewer", "converged", "needs-human", "error"}
MODES = {"dry-run", "assisted", "autonomous"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("loop state must be a JSON object")
    return value


def save(path: Path, state: dict[str, Any]) -> None:
    state = {**state, "updatedAt": utc_now()}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def init(args: argparse.Namespace) -> dict[str, Any]:
    if args.mode not in MODES:
        raise SystemExit(f"error: mode must be one of {sorted(MODES)}")
    state = {
        "version": 3,
        "runId": args.run_id,
        "repo": args.repo,
        "mode": args.mode,
        "status": "pending",
        "round": 0,
        "windowStart": args.window_start,
        "windowEnd": args.window_end,
        "timezone": args.timezone,
        "pendingPrs": [],
        "waitingReviewerPrs": [],
        "handledPrs": [],
        "fingerprint": None,
        "noProgressRounds": 0,
        "errorRetryCount": 0,
        "blockedReasons": [],
    }
    save(Path(args.state), state)
    return state


def parse_protocol(text: str) -> dict[str, str]:
    protocol: dict[str, str] = {}
    for key in ("RUN_ID", "REPO", "MODE", "ROUND", "WINDOW_END", "STATUS"):
        hit = re.search(rf"(?im)^\s*PRLOOP_{key}:\s*(.+?)\s*$", text or "")
        if hit:
            protocol[key.lower()] = hit.group(1).strip()
    return protocol


def actionable_threads(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    author = (snapshot.get("pr_author") or "").casefold()
    actionable: list[dict[str, Any]] = []
    for thread in snapshot.get("threads") or []:
        if thread.get("isResolved"):
            continue
        replies = thread.get("author_replies") or []
        # Threads with an author rebuttal still need reviewer acknowledgement, but are
        # not automatically safe to modify again. Keep them visible and stable.
        item = {
            "id": thread.get("id"),
            "root_author": thread.get("root_author") or "",
            "is_self_or_bot": (thread.get("root_author") or "").casefold() == author
            or (thread.get("root_author") or "").lower() in {"bot", "github-actions", "codecov"},
            "author_replied": bool(replies),
            "root_body_sha256": thread.get("root_body_sha256"),
            "head_changed_since_comment": bool(thread.get("head_changed_since_comment")),
            "viewerCanReply": bool(thread.get("viewerCanReply")),
            "viewerCanResolve": bool(thread.get("viewerCanResolve")),
        }
        actionable.append(item)
    return actionable


def required_checks(snapshot: dict[str, Any]) -> dict[str, Any]:
    checks = snapshot.get("ci") or {}
    unknown = (checks.get("required_source") or "unknown") == "unknown"
    return {
        "required_names": checks.get("required_names") or [],
        "required_source": checks.get("required_source") or "unknown",
        "required_unknown": unknown,
        "passed": checks.get("required_passed") or 0,
        "failed": checks.get("required_failed") or 0,
        "pending": checks.get("required_pending") or 0,
        "state": "unknown" if unknown else (
            "failed" if checks.get("required_failed") else
            ("running" if checks.get("required_pending") else "success")
        ),
    }


def snapshot_fingerprint(snapshot: dict[str, Any], review_findings: list[Any] | None = None) -> str:
    return digest({
        "repo": snapshot.get("repo"),
        "number": snapshot.get("number"),
        "head_sha": snapshot.get("head_sha"),
        "threads": actionable_threads(snapshot),
        "ci": required_checks(snapshot),
        "review_findings": review_findings or [],
    })


def classify_snapshot(snapshot: dict[str, Any]) -> str:
    if snapshot.get("draft"):
        return "draft"
    threads = actionable_threads(snapshot)
    ci = required_checks(snapshot)
    has_comments = bool(threads)
    if ci["state"] == "running":
        return "both" if has_comments else "ci-running"
    if ci["state"] == "failed":
        return "both" if has_comments else "ci"
    return "comments" if has_comments else "clean"


def update(args: argparse.Namespace) -> dict[str, Any]:
    state = load(Path(args.state))
    if not state:
        raise SystemExit(f"error: state not found: {args.state}")
    protocol_text = Path(args.report).read_text(encoding="utf-8") if args.report else (args.text or "")
    protocol = parse_protocol(protocol_text)
    status = protocol.get("status") or args.status
    if status and status not in STATUSES:
        raise SystemExit(f"error: invalid status: {status}")
    if status:
        state["status"] = status
    if protocol.get("round"):
        state["round"] = int(protocol["round"])
    if protocol.get("repo") and protocol["repo"] != state.get("repo"):
        raise SystemExit("error: report repo does not match loop state")
    if protocol.get("run_id") and protocol["run_id"] != state.get("runId"):
        state["runIdMismatch"] = True

    snapshots = []
    for raw in args.snapshot or []:
        snapshots.append(json.loads(Path(raw).read_text(encoding="utf-8")))
    previous_fingerprints = state.get("lastSnapshotFingerprints")
    if snapshots:
        new_fingerprints = [snapshot_fingerprint(item) for item in snapshots]
        state["lastSnapshotFingerprints"] = new_fingerprints
        state["lastClassification"] = {str(s["number"]): classify_snapshot(s) for s in snapshots}
        state["latestHeadShaByPr"] = {str(s["number"]): s["head_sha"] for s in snapshots}
        actionable_prs = [str(s["number"]) for s in snapshots if classify_snapshot(s) not in {"clean", "draft"}]
        state["pendingPrs"] = actionable_prs

    fingerprint_changed = args.fingerprint_changed
    if fingerprint_changed is None and snapshots and previous_fingerprints is not None:
        fingerprint_changed = new_fingerprints != previous_fingerprints
    if fingerprint_changed is not None:
        if fingerprint_changed:
            state["noProgressRounds"] = 0
        else:
            state["noProgressRounds"] = int(state.get("noProgressRounds") or 0) + 1
    if args.error:
        state["errorRetryCount"] = int(state.get("errorRetryCount") or 0) + 1
    elif status == "pending":
        state["errorRetryCount"] = 0
    save(Path(args.state), state)
    return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("init")
    new.add_argument("--state", required=True)
    new.add_argument("--run-id", required=True)
    new.add_argument("--repo", required=True)
    new.add_argument("--mode", required=True, choices=sorted(MODES))
    new.add_argument("--window-start", required=True)
    new.add_argument("--window-end", required=True)
    new.add_argument("--timezone", default="Asia/Shanghai")
    new.set_defaults(func=init)

    update_parser = sub.add_parser("update")
    update_parser.add_argument("--state", required=True)
    update_parser.add_argument("--report", help="report or final message text file")
    update_parser.add_argument("--text", help="inline final message")
    update_parser.add_argument("--status", choices=sorted(STATUSES))
    update_parser.add_argument("--snapshot", action="append")
    update_parser.add_argument("--error", action="store_true")
    update_parser.add_argument("--fingerprint-changed", type=lambda x: x.lower() in {"1", "true", "yes"})
    update_parser.set_defaults(func=update)

    show = sub.add_parser("show")
    show.add_argument("--state", required=True)
    show.set_defaults(func=lambda a: print(json.dumps(load(Path(a.state)), ensure_ascii=False, sort_keys=True)))
    return parser


def main() -> None:
    args = build_parser().parse_args()
    result = args.func(args)
    if args.command != "show":
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
