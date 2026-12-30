#!/usr/bin/env python3
"""Rerun failed infra-only GitHub Actions or Jenkins required checks."""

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
from urllib.parse import urlparse, urlunparse

RUN_ID_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?(?:/|$|\?)")
JENKINS_HOST = "jenkins-milvus-ci.milvus.io"
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure", "stale"}
FAILED_STATUS_STATES = {"failure", "error"}
JENKINS_RERUN_SLASH_COMMANDS = {
    "ci-v2/build": "/ci-rerun-build",
    "ci-v2/build-all": "/ci-rerun-build-all",
    "ci-v2/buildenv": "/ci-rerun-buildenv",
    "ci-v2/build-ut-cov": "/ci-rerun-build-ut-cov",
    "ci-v2/build-ut-cov-tcus": "/ci-rerun-build-ut-cov-tcus",
    "ci-v2/code-check": "/ci-rerun-code-check",
    "ci-v2/code-check-macos": "/ci-rerun-code-check-macos",
    "ci-v2/e2e-amd": "/ci-rerun-e2e-amd",
    "ci-v2/e2e-default": "/ci-rerun-e2e-default",
    "ci-v2/e2e-dist-wp": "/ci-rerun-e2e-dist-wp",
    "ci-v2/e2e-pulsar-wp": "/ci-rerun-e2e-pulsar-wp",
    "ci-v2/go-sdk": "/ci-rerun-gosdk",
    "ci-v2/gosdk-dist-wp": "/ci-rerun-gosdk-dist-wp",
    "ci-v2/gosdk-std": "/ci-rerun-gosdk-std",
    "ci-v2/ut": "/ci-rerun-ut",
    "ci-v2/ut-cpp": "/ci-rerun-ut-cpp",
    "ci-v2/ut-go": "/ci-rerun-ut-go",
    "ci-v2/ut-integration": "/ci-rerun-ut-integration",
}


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
    return {str(name).casefold() for name in ci.get("required_names") or []}


def is_required(name: str, snapshot: dict[str, Any], patterns: list[str]) -> bool:
    folded = str(name or "").casefold()
    if folded in required_names(snapshot):
        return True
    return any(re.search(pattern, name or "") for pattern in patterns)


def failed_required_workflow_runs(snapshot: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for check in snapshot.get("checks") or []:
        if not check.get("required") or not is_required(check.get("name"), snapshot, patterns):
            continue
        conclusion = str(check.get("conclusion") or "").lower()
        if conclusion not in FAILED_CONCLUSIONS:
            continue
        url = check.get("html_url") or ""
        match = RUN_ID_RE.search(url)
        if not match:
            continue
        checks.append({
            "name": check.get("name") or "",
            "conclusion": conclusion,
            "html_url": url,
            "run_id": int(match.group(1)),
            "job_id": int(match.group(2)) if match.group(2) else None,
            "provider": "github-actions",
        })
    return checks


def is_jenkins_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname == JENKINS_HOST


def normalize_jenkins_build_url(url: str) -> str:
    value = re.sub(r"/pipeline-overview/?$", "", url or "")
    return value if value.endswith("/") else f"{value}/"


def failed_required_jenkins_checks(snapshot: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for check in snapshot.get("checks") or []:
        if not check.get("required") or not is_required(check.get("name"), snapshot, patterns):
            continue
        conclusion = str(check.get("conclusion") or "").lower()
        if conclusion not in FAILED_CONCLUSIONS:
            continue
        build_url = normalize_jenkins_build_url(check.get("html_url") or "")
        if not is_jenkins_url(build_url) or not re.search(r"/\d+/?$", build_url):
            continue
        identity = (str(check.get("name") or "").casefold(), build_url)
        if identity in seen:
            continue
        seen.add(identity)
        checks.append({
            "name": check.get("name") or "",
            "conclusion": conclusion,
            "build_url": build_url,
            "provider": "jenkins",
        })

    ci = snapshot.get("ci") or {}
    for context in ci.get("status_contexts") or []:
        name = context.get("context") or context.get("name") or ""
        state = str(context.get("state") or "").lower()
        if not is_required(name, snapshot, patterns) or state not in FAILED_STATUS_STATES:
            continue
        build_url = normalize_jenkins_build_url(context.get("target_url") or "")
        if not is_jenkins_url(build_url) or not re.search(r"/\d+/?$", build_url):
            continue
        identity = (str(name).casefold(), build_url)
        if identity in seen:
            continue
        seen.add(identity)
        checks.append({
            "name": name,
            "conclusion": state,
            "build_url": build_url,
            "provider": "jenkins",
        })
    return checks


def split_jenkins_build_url(build_url: str) -> tuple[str, int] | None:
    parsed = urlparse(build_url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or not parts[-1].isdigit():
        return None
    parent_path = "/" + "/".join(parts[:-1]) + "/"
    parent = urlunparse((parsed.scheme, parsed.netloc, parent_path, "", "", ""))
    return parent, int(parts[-1])


def pr_number(snapshot: dict[str, Any]) -> int | None:
    value = snapshot.get("number")
    if isinstance(value, int) and value > 0:
        return value
    match = re.search(r"/pull/(\d+)(?:/|$)", str(snapshot.get("pr_url") or ""))
    return int(match.group(1)) if match else None


def advertised_jenkins_rerun_commands(repo: str, number: int) -> set[str]:
    endpoint = f"repos/{repo}/issues/{number}/comments?sort=created&direction=desc&per_page=100"
    ok, text = gh_api(endpoint)
    if not ok:
        raise SystemExit(f"error: cannot read PR CI rerun notices: {text}")
    try:
        comments = json.loads(text)
    except json.JSONDecodeError as error:
        raise SystemExit(f"error: invalid PR comments JSON: {error}")
    commands: set[str] = set()
    for comment in comments or []:
        body = str(comment.get("body") or "")
        if "[ci-v2-notice]" not in body:
            continue
        commands.update(re.findall(r"(?m)^\s*(?:[-*]\s*)?(/ci-rerun-[A-Za-z0-9_-]+)\b", body))
        break
    return commands


def jenkins_rerun_slash_command(check: dict[str, Any], advertised: set[str]) -> tuple[str | None, str | None]:
    name = str(check.get("name") or "").casefold()
    command = JENKINS_RERUN_SLASH_COMMANDS.get(name)
    if not command:
        return None, f"no known slash command for required check {check.get('name')}"
    if advertised and command not in advertised:
        return None, f"slash command {command} is not advertised by this PR's [ci-v2-notice]"
    return command, None


def post_jenkins_rerun_comment(repo: str, number: int, command: str) -> tuple[bool, str | None, str | None]:
    ok, text, transport_error = gh_post_json(
        f"repos/{repo}/issues/{number}/comments",
        {"body": command},
    )
    if not ok:
        return False, None, transport_error
    try:
        reply = json.loads(text)
    except json.JSONDecodeError as error:
        return False, None, f"invalid comment response JSON: {error}"
    html_url = reply.get("html_url")
    if not isinstance(html_url, str) or not html_url:
        return False, None, "GitHub did not return a comment URL"
    return True, html_url, None


def mask_token(text: str) -> str:
    token = os.environ.get("JENKINS_TOKEN")
    return re.sub(re.escape(token), "***", text or "") if token else text or ""


def jenkins_request(
    url: str,
    *,
    method: str = "GET",
    form: list[tuple[str, str]] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[bool, str]:
    user = os.environ.get("JENKINS_USER")
    token = os.environ.get("JENKINS_TOKEN")
    if not user or not token:
        return False, "JENKINS_USER/JENKINS_TOKEN are not set"
    command = [
        "curl", "--fail", "--silent", "--show-error", "--location", "-g",
        "-u", f"{user}:{token}", "-X", method,
    ]
    for name, value in (form or []):
        command.extend(["--data-urlencode", f"{name}={value}"])
    for name, value in (headers or {}).items():
        command.extend(["-H", f"{name}: {value}"])
    command.append(url)
    try:
        completed = subprocess.run(command, check=True, text=True, capture_output=True)
        return True, completed.stdout
    except subprocess.CalledProcessError as error:
        return False, mask_token(error.stderr or f"Jenkins {method} request failed")[:500]


def jenkins_crumb(job_url: str) -> dict[str, str]:
    parsed = urlparse(job_url)
    root = urlunparse((parsed.scheme, parsed.netloc, "/", "", "", ""))
    ok, text = jenkins_request(f"{root}/crumbIssuer/api/json")
    if not ok:
        return {}
    try:
        value = json.loads(text)
        return {"Jenkins-Crumb": str(value.get("crumb") or "")}
    except (json.JSONDecodeError, TypeError):
        return {}


def old_jenkins_parameters(build_url: str) -> tuple[list[tuple[str, str]], str | None]:
    metadata_url = (
        f"{build_url.rstrip('/')}/api/json"
        "?tree=number,result,url,actions[parameters[name,value,_class]]"
    )
    ok, text = jenkins_request(metadata_url)
    if not ok:
        return [], text
    try:
        metadata = json.loads(text)
    except json.JSONDecodeError as error:
        return [], f"invalid Jenkins metadata JSON: {error}"
    parameters: list[tuple[str, str]] = []
    for action in metadata.get("actions") or []:
        if not str(action.get("_class") or "").endswith("ParametersAction"):
            continue
        for parameter in action.get("parameters") or []:
            name = str(parameter.get("name") or "")
            value = parameter.get("value")
            if str(parameter.get("_class") or "").endswith("BooleanParameterValue"):
                value = "true" if value else "false"
            if name:
                parameters.append((name, str(value)))
    if not parameters:
        return [], "old Jenkins build has no parameters; cannot safely buildWithParameters"
    return parameters, None


def trigger_jenkins_rebuild(check: dict[str, Any]) -> tuple[bool, str | None]:
    split = split_jenkins_build_url(check.get("build_url") or "")
    if not split:
        return False, "invalid Jenkins build URL"
    job_url, _ = split
    parameters, error = old_jenkins_parameters(check["build_url"])
    if error:
        return False, error
    crumb = jenkins_crumb(job_url)
    return jenkins_request(
        f"{job_url}buildWithParameters",
        method="POST",
        form=parameters,
        headers=crumb,
    )


def gh_api(endpoint: str, method: str = "GET") -> tuple[bool, str]:
    command = ["gh", "api", endpoint]
    if method != "GET":
        command.extend(["-X", method])
    try:
        completed = subprocess.run(command, check=True, text=True, capture_output=True)
        return True, completed.stdout
    except subprocess.CalledProcessError as error:
        return False, error.stderr or f"GitHub API {method} {endpoint} failed"


def gh_post_json(endpoint: str, fields: dict[str, str]) -> tuple[bool, str, str | None]:
    command = ["gh", "api", endpoint, "-X", "POST"]
    for key, value in fields.items():
        command.extend(["-f", f"{key}={value}"])
    try:
        completed = subprocess.run(command, check=True, text=True, capture_output=True)
    except subprocess.CalledProcessError as error:
        return False, error.stderr or f"GitHub POST {endpoint} failed", None
    return True, completed.stdout, None


def selected_checks(checks: list[dict[str, Any]], check_name: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    wanted = str(check_name or "").casefold()
    if not wanted:
        return checks, []
    selected = [check for check in checks if str(check.get("name") or "").casefold() == wanted]
    if selected:
        return selected, []
    return [], checks


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--state", type=Path, help="loop state used to record rerun attempts")
    parser.add_argument("--provider", choices=("github-actions", "jenkins"), default="github-actions")
    parser.add_argument("--check-name", help="rerun only this required check")
    parser.add_argument("--cause", choices=("infra",), required=True)
    parser.add_argument(
        "--method",
        choices=("pr-comment", "jenkins-api"),
        default="pr-comment",
        help="Jenkins rerun transport: PR slash command (default) or Jenkins rebuild API",
    )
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
    patterns = (snapshot.get("ci") or {}).get("required_patterns") or []

    if args.provider == "jenkins":
        all_failed = failed_required_jenkins_checks(snapshot, patterns)
    else:
        all_failed = failed_required_workflow_runs(snapshot, patterns)
    failed, skipped_unknown = selected_checks(all_failed, args.check_name)
    if skipped_unknown:
        names = ", ".join(str(item.get("name")) for item in skipped_unknown)
        raise SystemExit(f"error: required failed check not found: {names}")
    if not failed:
        print(json.dumps({"requested_count": 0, "skipped_count": 0, "results": [], "message": "no matching failed required check"}))
        return

    number = pr_number(snapshot)
    advertised: set[str] = set()
    if args.provider == "jenkins" and args.method == "pr-comment" and not args.dry_run:
        if number is None:
            raise SystemExit("error: snapshot must contain PR number for Jenkins PR-comment rerun")
        advertised = advertised_jenkins_rerun_commands(repo, number)

    attempts: list[dict[str, Any]] = []
    if args.state and args.state.exists():
        attempts = load_json(args.state).get("ciRerunAttempts") or []

    requested: list[dict[str, Any]] = []
    for check in failed:
        if args.provider == "jenkins":
            identity = str(check.get("build_url") or "")
            already = any(
                str(item.get("provider")) == "jenkins"
                and item.get("head_sha") == head_sha
                and item.get("build_url") == identity
                for item in attempts
            )
            if already and not args.force:
                requested.append({**check, "requested": False, "dry_run": args.dry_run, "reason": "already rerun for this head"})
                continue
            ok = True
            error = None
            comment_url = None
            slash_command = None
            if not args.dry_run:
                if args.method == "pr-comment":
                    slash_command, command_error = jenkins_rerun_slash_command(check, advertised)
                    if command_error:
                        ok, error = False, command_error
                    else:
                        ok, comment_url, error = post_jenkins_rerun_comment(repo, number, slash_command)
                else:
                    ok, error = trigger_jenkins_rebuild(check)
            split = split_jenkins_build_url(check["build_url"])
            requested.append({
                **check,
                "build_number": split[1] if split else None,
                "method": args.method,
                "slash_command": slash_command,
                "comment_url": comment_url,
                "requested": ok and not args.dry_run,
                "dry_run": args.dry_run,
                "already_rerun": already,
                "cause": args.cause,
                "error": error,
            })
        else:
            run_id = check["run_id"]
            already = any(
                str(item.get("provider") or "github-actions") == "github-actions"
                and item.get("head_sha") == head_sha
                and str(item.get("run_id")) == str(run_id)
                for item in attempts
            )
            if already and not args.force:
                requested.append({**check, "requested": False, "dry_run": args.dry_run, "reason": "already rerun for this head"})
                continue
            endpoint = f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs"
            ok = True
            error = None
            if not args.dry_run:
                ok, error = gh_api(endpoint, "POST")
            requested.append({
                **check,
                "requested": ok and not args.dry_run,
                "dry_run": args.dry_run,
                "already_rerun": already,
                "cause": args.cause,
                "error": error,
            })

    attempted = [item for item in requested if item.get("requested")]
    if not args.dry_run and args.state and attempted:
        state_value = load_json(args.state) if args.state.exists() else {}
        all_attempts = state_value.get("ciRerunAttempts") or []
        now = datetime.now(timezone.utc).isoformat()
        for item in attempted:
            record = {
                "provider": args.provider,
                "head_sha": head_sha,
                "check_name": item.get("name"),
                "cause": args.cause,
                "requested_at": now,
            }
            if args.provider == "jenkins":
                record["build_url"] = item.get("build_url")
                record["build_number"] = item.get("build_number")
                record["method"] = item.get("method")
                record["slash_command"] = item.get("slash_command")
                record["comment_url"] = item.get("comment_url")
            else:
                record["run_id"] = item.get("run_id")
            all_attempts.append(record)
        state_value["ciRerunAttempts"] = all_attempts
        save_json(args.state, state_value)

    print(json.dumps({
        "repo": repo,
        "head_sha": head_sha,
        "provider": args.provider,
        "cause": args.cause,
        "requested_count": len(attempted),
        "skipped_count": len(requested) - len(attempted),
        "results": requested,
    }, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
