#!/usr/bin/env python3
"""Rerun failed GitHub Actions jobs for required checks on the snapshot head."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RUN_ID_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?(?:/|$|\?)")


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"error: cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise SystemExit(f"error: {path} must contain a JSON object")
    return value


def save_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def required_names(snapshot: dict[str, Any]) -> set[str]:
    ci = snapshot.get("ci") or {}
    names = {str(name).casefold() for name in ci.get("required_names") or []}
    patterns = ci.get("required_patterns") or []
    return names


def is_required(name: str, snapshot: dict[str, Any], patterns: list[str]) -> bool:
    folded = str(name or "").casefold()
    if folded in required_names(snapshot):
        return True
    return any(re.search(pattern, name or "") for pattern in patterns)


def failed_required_check_runs(snapshot: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    checks = []
    seen_runs: set[int] = set()
    for check in snapshot.get("checks") or []:
        if not check.get("required") or not is_required(check.get("name"), snapshot, patterns):
            continue
        conclusion = str(check.get("conclusion") or "").lower()
        if conclusion not in {"failure", "timed_out", "startup_failure", "stale"}:
            continue
        url = check.get("html_url") or ""
        match = RUN_ID_RE.search(url)
        if not match:
            continue
        run_id = int(match.group(1))
        checks.append({
            "name": check.get("name") or "",
            "conclusion": conclusion,
            "html_url": url,
            "run_id": run_id,
            "job_id": int(match.group(2)) if match.group(2) else None,
        })
        seen_runs.add(run_id)
    return checks


def gh_api(endpoint: str, method: str = "GET") -> tuple[bool, str]:
    command = ["gh", "api", endpoint]
    if method != "GET":
        command.extend(["-X", method])
    try:
        completed = subprocess.run(command, check=True, text=True, capture_output=True)
        return True, completed.stdout
    except subprocess.CalledProcessError as error:
        return False, error.stderr or f"GitHub API {method} {endpoint} failed"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--state", type=Path, help="loop state used to record rerun attempts")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="retry even if this run was already rerun")
    args = parser.parse_args()

    snapshot = load_json(args.snapshot)
    if snapshot.get("version") != 3:
        raise SystemExit("error: snapshot must use version 3")
    repo = str(snapshot.get("repo") or "")
    head_sha = str(snapshot.get("head_sha") or "")
    if not repo or not head_sha:
        raise SystemExit("error: snapshot must contain repo and head_sha")
    ci = snapshot.get("ci") or {}
    patterns = ci.get("required_patterns") or []
    failed = failed_required_check_runs(snapshot, patterns)
    if not failed:
        print(json.dumps({"requested": 0, "runs": [], "message": "no rerunnable failed required check runs"}))
        return

    attempts: list[dict[str, Any]] = []
    if args.state and args.state.exists():
        state_value = load_json(args.state)
        attempts = state_value.get("ciRerunAttempts") or []
    previous = {
        str(item.get("run_id"))
        for item in attempts
        if item.get("head_sha") == head_sha
    }

    requested: list[dict[str, Any]] = []
    for check in failed:
        run_id = check["run_id"]
        already = str(run_id) in previous
        if already and not args.force:
            requested.append({**check, "requested": False, "reason": "already rerun for this head"})
            continue
        endpoint = f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs"
        ok = True
        error = None
        if args.dry_run:
            ok, error = True, None
        else:
            ok, error = gh_api(endpoint, "POST")
        requested.append({
            **check,
            "requested": ok and not args.dry_run,
            "dry_run": args.dry_run,
            "already_rerun": already,
            "error": error,
        })

    if not args.dry_run:
        now = datetime.now(timezone.utc).isoformat()
        for item in requested:
            if not item.get("requested"):
                continue
        # Record after successful POSTs below; construction is separated to keep
        # all attempted runs visible even if one POST fails.
        pass

    attempted = [item for item in requested if item.get("requested")]
    if not args.dry_run and args.state:
        state_value = load_json(args.state) if args.state.exists() else {}
        all_attempts = state_value.get("ciRerunAttempts") or []
        all_attempts.extend({
            "head_sha": head_sha,
            "run_id": item["run_id"],
            "check_name": item.get("name"),
            "requested_at": now,
        } for item in attempted)
        state_value["ciRerunAttempts"] = all_attempts
        save_json(args.state, state_value)

    print(json.dumps({
        "repo": repo,
        "head_sha": head_sha,
        "requested_count": len(attempted),
        "skipped_count": len(requested) - len(attempted),
        "results": requested,
    }, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
