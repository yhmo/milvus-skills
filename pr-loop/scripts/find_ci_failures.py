#!/usr/bin/env python3
"""Locate failed required CI checks for one PR and extract log snippets."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

FAILED_CONCLUSIONS = {
    "failure",
    "timed_out",
    "action_required",
    "startup_failure",
    "cancelled",
    "stale",
}
ANNOTATION_LINE = re.compile(
    r"(?:^|\s)(?:ERROR|FAILED|FAIL|Fatal|error[:\s]|Exception|Traceback|Error output)",
    re.IGNORECASE,
)
CONTEXT_BEFORE = 2
CONTEXT_AFTER = 6
MAX_SNIPPET_LINES = 40
JENKINS_HOST = "jenkins-milvus-ci.milvus.io"
FAILED_STATUS_STATES = {"failure", "error"}


def failed_required_checks(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    if snapshot.get("version") != 3:
        raise SystemExit("error: snapshot must use version 3")
    ci = snapshot.get("ci") or {}
    required_names = {str(name).casefold() for name in ci.get("required_names") or []}
    required_patterns = ci.get("required_patterns") or []

    def is_required(name: str) -> bool:
        folded = str(name or "").casefold()
        return folded in required_names or any(
            re.search(pattern, name or "") for pattern in required_patterns
        )

    failed: list[dict[str, Any]] = [
        {
            "id": check.get("id"),
            "name": check.get("name") or "",
            "conclusion": check.get("conclusion"),
            "html_url": check.get("html_url") or "",
            "check_suite_id": check.get("check_suite_id"),
            "source": "check_run",
        }
        for check in snapshot.get("checks", [])
        if check.get("required") and check.get("conclusion") in FAILED_CONCLUSIONS
    ]
    seen = {(str(item.get("name") or "").casefold(), item.get("html_url") or "") for item in failed}
    for context in snapshot.get("ci", {}).get("status_contexts") or []:
        name = context.get("context") or context.get("name") or ""
        state = str(context.get("state") or "").lower()
        url = context.get("target_url") or ""
        identity = (name.casefold(), url)
        if not is_required(name) or state not in FAILED_STATUS_STATES or identity in seen:
            continue
        seen.add(identity)
        failed.append({
            "id": None,
            "name": name,
            "conclusion": state,
            "html_url": url,
            "check_suite_id": None,
            "source": "status_context",
        })
    return failed


def is_jenkins_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname == JENKINS_HOST


def append_path(url: str, path: str) -> str:
    parsed = urlparse(url)
    separator = "&" if parsed.query else "?"
    return urlunparse(parsed._replace(query=f"{parsed.query}{separator}{path}" if parsed.query else path.lstrip("?&")))


def jenkins_fetch(url: str) -> tuple[str | None, str | None]:
    user = os.environ.get("JENKINS_USER")
    token = os.environ.get("JENKINS_TOKEN")
    if not user or not token:
        return None, "JENKINS_USER/JENKINS_TOKEN are not set"
    try:
        completed = subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location", "-u", f"{user}:{token}", url],
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as error:
        message = re.sub(re.escape(token), "***", error.stderr or "Jenkins request failed")
        return None, message[:500]
    return completed.stdout, None


def jenkins_finding(check: dict[str, Any], logs_dir: Path | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "check_name": check.get("name"),
        "conclusion": check.get("conclusion"),
        "html_url": check.get("html_url") or "",
        "source": "jenkins",
        "job_metadata": None,
        "console_log": None,
        "jobs": [],
        "snippets": [],
    }
    job_url = re.sub(r"/pipeline-overview/?$", "", check.get("html_url") or "")
    if not is_jenkins_url(job_url):
        entry["log_access"] = "unavailable: no Jenkins job URL in snapshot"
        return entry
    entry["job_url"] = job_url
    user = os.environ.get("JENKINS_USER")
    token = os.environ.get("JENKINS_TOKEN")
    if not user or not token:
        entry["log_access"] = "unavailable: JENKINS_USER/JENKINS_TOKEN are not set"
        return entry

    metadata_text, error = jenkins_fetch(append_path(job_url + "/api/json", "tree=number,result,duration,timestamp,building,url"))
    if metadata_text:
        try:
            metadata = json.loads(metadata_text)
            entry["job_metadata"] = {
                key: metadata.get(key)
                for key in ("number", "result", "duration", "timestamp", "building", "url")
            }
        except json.JSONDecodeError:
            entry["job_metadata"] = None
    else:
        entry["log_access"] = f"metadata unavailable: {error}"

    console_text, error = jenkins_fetch(job_url + "/consoleText")
    if console_text is None:
        entry["log_access"] = f"console unavailable: {error}"
        return entry
    if logs_dir is None:
        entry["log_access"] = "console fetched; --logs-dir not provided"
        entry["snippets"] = extract_snippets(console_text.splitlines())
        return entry
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", check.get("name") or "jenkins")
    log_path = logs_dir / f"{slug}-jenkins.log"
    log_path.write_text(console_text, encoding="utf-8", errors="replace")
    entry["console_log"] = str(log_path)
    entry["log_access"] = "console fetched"
    entry["snippets"] = [
        {"log_file": str(log_path), **snippet}
        for snippet in extract_snippets(console_text.splitlines())
    ]
    return entry


def gh_json(endpoint: str) -> Any:
    completed = subprocess.run(
        ["gh", "api", endpoint],
        check=True,
        text=True,
        capture_output=True,
    )
    return json.loads(completed.stdout)


def gh_raw(endpoint: str) -> str:
    completed = subprocess.run(
        ["gh", "api", endpoint],
        check=True,
        text=True,
        capture_output=True,
    )
    return completed.stdout


def find_run_for_suite(repo_full: str, head_sha: str, suite_id: int | None) -> dict[str, Any] | None:
    endpoint = f"repos/{repo_full}/actions/runs?head_sha={head_sha}&per_page=100"
    try:
        payload = gh_json(endpoint)
    except subprocess.CalledProcessError:
        return None
    for run in payload.get("workflow_runs", []):
        if suite_id is None or run.get("check_suite_id") == suite_id:
            return run
    return None


def job_logs(repo_full: str, run_id: int) -> list[dict[str, Any]]:
    endpoint = f"repos/{repo_full}/actions/runs/{run_id}/jobs"
    jobs: list[dict[str, Any]] = []
    try:
        payload = gh_json(endpoint)
    except subprocess.CalledProcessError:
        return jobs
    for job in payload.get("jobs", []):
        entries: list[dict[str, Any]] = []
        for step in job.get("steps", []):
            if not step.get("conclusion") or step.get("conclusion") == "success":
                continue
            entries.append(
                {
                    "name": step.get("name") or "",
                    "conclusion": step.get("conclusion") or "",
                    "number": step.get("number"),
                }
            )
        jobs.append(
            {
                "id": job.get("id"),
                "name": job.get("name") or "",
                "conclusion": job.get("conclusion"),
                "failed_steps": entries,
            }
        )
    return jobs


def extract_snippets(log_lines: list[str], max_lines: int = MAX_SNIPPET_LINES) -> list[dict[str, Any]]:
    snippets: list[dict[str, Any]] = []
    last_end = -1
    for index, line in enumerate(log_lines):
        if not ANNOTATION_LINE.search(line):
            continue
        if index <= last_end:
            continue
        start = max(0, index - CONTEXT_BEFORE)
        end = min(len(log_lines), index + CONTEXT_AFTER)
        snippet_lines = log_lines[start:end]
        if len(log_lines) > end:
            snippet_lines.append("... (truncated)")
        snippets.append(
            {
                "line": index + 1,
                "text": "\n".join(snippet_lines)[:4000],
            }
        )
        last_end = end - 1
        if len(snippets) >= 5:
            break
    return snippets[:3]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--logs-dir", type=Path, help="directory for downloaded log files and snippets")
    parser.add_argument("--output", type=Path, help="JSON result path (default: stdout)")
    args = parser.parse_args()

    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"error: cannot read snapshot {args.snapshot}: {error}") from error
    if not isinstance(snapshot, dict):
        raise SystemExit("error: snapshot must contain a JSON object")

    failed = failed_required_checks(snapshot)
    repo_full = snapshot["repo"]
    head_sha = snapshot["head_sha"]
    logs_dir = None
    if args.logs_dir is not None:
        logs_dir = args.logs_dir
        logs_dir.mkdir(parents=True, exist_ok=True)

    findings: list[dict[str, Any]] = []
    for check in failed:
        if is_jenkins_url(check.get("html_url") or ""):
            findings.append(jenkins_finding(check, logs_dir))
            continue
        run = find_run_for_suite(repo_full, head_sha, check["check_suite_id"])
        entry: dict[str, Any] = {
            "check_name": check["name"],
            "conclusion": check["conclusion"],
            "html_url": check["html_url"],
            "run_id": run.get("id") if run else None,
            "run_url": run.get("html_url") if run else None,
            "jobs": [],
            "snippets": [],
        }
        if run and run.get("id"):
            jobs = job_logs(repo_full, int(run["id"]))
            entry["jobs"] = [
                {
                    "id": job["id"],
                    "name": job["name"],
                    "conclusion": job["conclusion"],
                    "failed_steps": job["failed_steps"],
                }
                for job in jobs
                if job["failed_steps"]
            ]
            for job in jobs:
                if not job["failed_steps"] or not job.get("id"):
                    continue
                log_path = None
                if logs_dir is not None:
                    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", check["name"])
                    try:
                        text = gh_raw(f"repos/{repo_full}/actions/jobs/{job['id']}/logs")
                    except subprocess.CalledProcessError:
                        text = ""
                    if text:
                        log_path = logs_dir / f"{slug}-job{job['id']}.log"
                        log_path.write_text(text, encoding="utf-8", errors="replace")
                        lines = text.splitlines()
                        snippets = extract_snippets(lines)
                        entry["snippets"].extend(
                            {
                                "job_id": job["id"],
                                "step": failed_step["name"],
                                "log_file": str(log_path),
                                "line": snippet["line"],
                                "text": snippet["text"],
                            }
                            for failed_step in job["failed_steps"]
                            for snippet in snippets
                        )
        findings.append(entry)

    result = {
        "version": 1,
        "repo": repo_full,
        "head_sha": head_sha,
        "failed_required_checks": findings,
    }
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"failed_required_checks": len(findings)}, sort_keys=True))


if __name__ == "__main__":
    main()
