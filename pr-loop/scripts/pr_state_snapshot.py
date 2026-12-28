#!/usr/bin/env python3
"""Capture the full review-thread and CI state of one of the user's PRs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any


THREAD_QUERY = r"""
query($owner:String!,$repo:String!,$number:Int!,$after:String){
  repository(owner:$owner,name:$repo){
    pullRequest(number:$number){
      url state headRefOid isDraft baseRefName author{login}
      labels(first:100){pageInfo{hasNextPage} nodes{name}}
      files(first:100){pageInfo{hasNextPage} nodes{path}}
      statusCheckRollup{
        state
        contexts(first:100){
          pageInfo{hasNextPage endCursor}
          nodes{
            __typename
            ... on CheckRun{name status conclusion detailsUrl}
            ... on StatusContext{context state targetUrl}
          }
        }
      }
      reviewThreads(first:100,after:$after){
        pageInfo{hasNextPage endCursor}
        nodes{
          id isResolved isOutdated viewerCanReply viewerCanResolve path line originalLine
          comments(first:100){
            pageInfo{hasNextPage endCursor}
            nodes{
              databaseId author{login} body createdAt url
              commit{oid}
              originalCommit{oid}
            }
          }
        }
      }
    }
  }
}
"""

COMMENTS_QUERY = r"""
query($id:ID!,$after:String){
  node(id:$id){
    ... on PullRequestReviewThread{
      comments(first:100,after:$after){
        pageInfo{hasNextPage endCursor}
        nodes{
          databaseId author{login} body createdAt url
          commit{oid}
          originalCommit{oid}
        }
      }
    }
  }
}
"""


def gh_graphql(query: str, fields: dict[str, Any]) -> dict[str, Any]:
    command = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in fields.items():
        if value is None:
            continue
        flag = "-F" if isinstance(value, int) else "-f"
        command.extend([flag, f"{key}={value}"])
    completed = subprocess.run(command, check=True, text=True, capture_output=True)
    payload = json.loads(completed.stdout)
    if payload.get("errors"):
        raise SystemExit(f"GraphQL error: {payload['errors']}")
    return payload["data"]


def gh_rest(endpoint: str) -> Any:
    completed = subprocess.run(
        ["gh", "api", endpoint],
        check=True,
        text=True,
        capture_output=True,
    )
    return json.loads(completed.stdout)


def authenticated_login() -> str:
    completed = subprocess.run(
        ["gh", "api", "user", "--jq", ".login"],
        check=True,
        text=True,
        capture_output=True,
    )
    login = completed.stdout.strip()
    if not login:
        raise SystemExit("error: gh api user returned an empty login")
    return login


def body_sha256(body: Any) -> str:
    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def fetch_extra_comments(thread_id: str, after: str | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    cursor = after
    while cursor:
        data = gh_graphql(COMMENTS_QUERY, {"id": thread_id, "after": cursor})
        connection = data["node"]["comments"]
        result.extend(connection["nodes"])
        cursor = connection["pageInfo"]["endCursor"] if connection["pageInfo"]["hasNextPage"] else None
    return result


def conclusion_counts(
    required_names: list[str],
    checks: list[dict[str, Any]],
    required_patterns: list[str] | None = None,
    status_contexts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    names = {name.casefold() for name in required_names}
    contexts = status_contexts or []
    observed: list[tuple[str, Any]] = [
        (check.get("name") or "", check) for check in checks
    ]
    observed.extend(
        (context.get("context") or context.get("name") or "", context)
        for context in contexts
    )
    passed = 0
    failed = 0
    pending = 0
    requirement_count = 0

    def status_success(item: dict[str, Any]) -> bool:
        return str(item.get("conclusion") or item.get("state") or "").lower() == "success"

    def status_pending(item: dict[str, Any]) -> bool:
        # CheckRun has status/conclusion; StatusContext has terminal state only.
        if "status" in item:
            return item.get("conclusion") is None or str(item.get("status") or "").lower() != "completed"
        if "conclusion" in item:
            return item.get("conclusion") is None
        if item.get("state") is None:
            return True
        return str(item.get("state") or "").lower() in {"pending", "expected"}

    for name in required_names:
        matches = [value for observed_name, value in observed if observed_name.casefold() == name.casefold()]
        requirement_count += 1
        if not matches:
            pending += 1
            continue
        success_seen = any(status_success(item) for item in matches)
        pending_seen = any(status_pending(item) for item in matches)
        if success_seen and not pending_seen:
            passed += 1
        elif pending_seen:
            pending += 1
        else:
            failed += 1

    for pattern in required_patterns or []:
        requirement_count += 1
        try:
            matches = [value for observed_name, value in observed if re.search(pattern, observed_name)]
        except re.error:
            pending += 1
            continue
        if not matches:
            pending += 1
            continue
        success_seen = any(status_success(item) for item in matches)
        pending_seen = any(status_pending(item) for item in matches)
        if success_seen and not pending_seen:
            passed += 1
        elif pending_seen:
            pending += 1
        else:
            failed += 1

    return {
        "required_total": requirement_count,
        "required_passed": passed,
        "required_failed": failed,
        "required_pending": pending,
    }


def resolve_required_names(
    owner: str,
    repo: str,
    base_branch: str,
    injected: str | None,
    context: dict[str, Any] | None = None,
) -> tuple[list[str], str]:
    spec = resolve_required_spec(owner, repo, base_branch, injected, context)
    return spec["required_names"], spec["required_source"]


def resolve_required_spec(
    owner: str,
    repo: str,
    base_branch: str,
    injected: str | None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if injected:
        return {
            "required_names": [name.strip() for name in injected.split(",") if name.strip()],
            "required_patterns": [],
            "required_source": "injected",
        }
    requirements: list[dict[str, Any]] = []
    endpoint = f"repos/{owner}/{repo}/branches/{base_branch}/protection"
    completed = subprocess.run(
        ["gh", "api", endpoint, "--jq", ".required_status_checks.contexts"],
        text=True,
        capture_output=True,
    )
    if completed.returncode == 0:
        try:
            names = json.loads(completed.stdout)
            if isinstance(names, list):
                requirements.append({
                    "required_names": [str(name) for name in names],
                    "required_patterns": [],
                    "required_source": "branch_protection",
                })
        except json.JSONDecodeError:
            pass
    names, patterns = load_mergify_requirements(owner, repo, context)
    if names or patterns:
        requirements.append({
            "required_names": names,
            "required_patterns": patterns,
            "required_source": "mergify",
        })
    if not requirements:
        return {"required_names": [], "required_patterns": [], "required_source": "unknown"}
    sources = [entry["required_source"] for entry in requirements]
    merged_names: list[str] = []
    merged_patterns: list[str] = []
    seen_names: set[str] = set()
    seen_patterns: set[str] = set()
    for entry in requirements:
        for name in entry["required_names"]:
            folded = name.casefold()
            if folded not in seen_names:
                seen_names.add(folded)
                merged_names.append(name)
        for pattern in entry["required_patterns"]:
            if pattern not in seen_patterns:
                seen_patterns.add(pattern)
                merged_patterns.append(pattern)
    return {
        "required_names": merged_names,
        "required_patterns": merged_patterns,
        "required_source": "+".join(sources),
    }


MERGIFY_PATHS = (
    ".github/mergify.yml",
    ".github/mergify.yaml",
    ".mergify.yml",
    ".mergify.yaml",
    "mergify.yml",
    "mergify.yaml",
)


def load_mergify_requirements(
    owner: str,
    repo: str,
    context: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Read exact check requirements from the repository's Mergify config.

    Mergify reads its rules from the default branch, so we do not ask for the
    PR-head copy. A missing or unreadable config is not an error; the caller
    remains required-unknown unless another source succeeds.
    """
    try:
        default_branch = gh_rest(f"repos/{owner}/{repo}").get("default_branch") or ""
    except subprocess.CalledProcessError:
        default_branch = ""
    refs = [ref for ref in (default_branch, "HEAD") if ref]
    for ref in refs:
        for path in MERGIFY_PATHS:
            try:
                payload = gh_rest(f"repos/{owner}/{repo}/contents/{path}?ref={ref}")
                if payload.get("encoding") != "base64":
                    continue
                import base64

                content = base64.b64decode(payload.get("content") or "").decode("utf-8")
                names, patterns = extract_mergify_requirements(content, context)
                if names or patterns:
                    return names, patterns
            except (subprocess.CalledProcessError, json.JSONDecodeError, UnicodeError):
                continue
    return [], []


def load_mergify_required_names(owner: str, repo: str, context: dict[str, Any] | None = None) -> list[str]:
    names, _ = load_mergify_requirements(owner, repo, context)
    return names


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _section_lines(text: str, section: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    inside = False
    section_indent = -1
    for raw in text.splitlines():
        stripped = raw.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = _indent(stripped)
        if not inside and stripped.strip() == f"{section}:":
            inside = True
            section_indent = indent
            continue
        if inside and indent <= section_indent:
            break
        if inside:
            lines.append((indent, stripped.strip()))
    return lines


def _item_ranges(lines: list[tuple[int, str]]) -> list[tuple[int, int]]:
    starts = [index for index, (_, value) in enumerate(lines) if value.startswith("- ")]
    if not starts:
        return []
    item_indent = min(lines[index][0] for index in starts)
    starts = [index for index in starts if lines[index][0] == item_indent]
    ranges: list[tuple[int, int]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        ranges.append((start, end))
    # Ignore malformed indentation after the first list item.
    return [(start, end) for start, end in ranges if lines[start][0] == item_indent]


def _condition_names(conditions: list[str]) -> list[str]:
    names: list[str] = []
    for condition in conditions:
        value = _unquote(condition)
        # Negated conditions and regex/prefix conditions do not identify one
        # concrete required check name.
        if value.startswith("-") or "check-success=" not in value:
            continue
        tail = value.split("check-success=", 1)[1]
        name = _unquote(tail)
        if name:
            names.append(name)
    return names


def _load_mergify_document(text: str) -> dict[str, Any] | None:
    try:
        import yaml
    except ImportError:
        return None
    try:
        document = yaml.safe_load(text)
    except Exception:
        return None
    return document if isinstance(document, dict) else None


def _condition_parts(condition: str) -> tuple[bool, str, str, str] | None:
    value = condition.strip()
    negated = value.startswith("-")
    if negated:
        value = value[1:].strip()
    match = re.match(r"^([^=~]+?)(~=|=)(.*)$", value)
    if not match:
        return None
    return negated, match.group(1).strip(), match.group(2), _unquote(match.group(3))


def _is_check_requirement(condition: str) -> tuple[bool, str, str]:
    parts = _condition_parts(condition)
    if not parts:
        return False, "", ""
    _, key, operator, value = parts
    if not re.match(r"^(check|status)-(success|pending|failure)$", key):
        return False, "", ""
    if operator == "~=":
                return True, "pattern", f"re:{value}"
    return True, "exact", value


def _condition_applicable(condition: Any, context: dict[str, Any]) -> bool:
    """Return whether a non-CI condition can apply to this PR.

    Check conditions are treated as applicable because their names are the
    requirements we are trying to infer. Unknown Mergify fields are also kept
    permissive; exact CI names are auditable in the snapshot instead of being
    silently discarded.
    """
    if isinstance(condition, str):
        parts = _condition_parts(condition)
        if not parts:
            return True
        negated, key, operator, value = parts
        result = True
        if key == "base" and operator == "=":
            result = context.get("base_branch") == value
        elif key == "base" and operator == "~=":
            try:
                result = bool(re.search(value, context.get("base_branch") or ""))
            except re.error:
                result = True
        elif key == "label" and operator == "=":
            result = value in set(context.get("labels") or [])
        elif key in {"files", "changed_files"}:
            if not context.get("files_complete", True):
                result = True
            else:
                paths = context.get("files") or []
                if operator == "=":
                    result = value in set(paths)
                else:
                    try:
                        result = any(re.search(value, path) for path in paths)
                    except re.error:
                        result = True
        elif key.split("-", 1)[0] in {"check", "status"}:
            # Check/status predicates are requirements to infer, not repo/file
            # applicability predicates. Negated pending/failure guards can still
            # belong to an otherwise applicable merge/queue rule.
            return True
        return result != negated
    if isinstance(condition, list):
        return all(_condition_applicable(item, context) for item in condition)
    if isinstance(condition, dict):
        def grouped(value: Any) -> list[Any]:
            return value if isinstance(value, list) else [value]

        if "and" in condition:
            return all(_condition_applicable(item, context) for item in grouped(condition["and"]))
        if "or" in condition:
            return any(_condition_applicable(item, context) for item in grouped(condition["or"]))
        if "not" in condition:
            return not any(_condition_applicable(item, context) for item in grouped(condition["not"]))
    return True


def _walk_conditions(condition: Any) -> list[Any]:
    if condition is None:
        return []
    if isinstance(condition, str):
        return [condition]
    if isinstance(condition, list):
        result: list[Any] = []
        for item in condition:
            result.extend(_walk_conditions(item))
        return result
    if isinstance(condition, dict):
        result = []
        for key in ("and", "or", "not"):
            if key in condition:
                result.extend(_walk_conditions(condition[key]))
        return result
    return [str(condition)]


def _requirement_names_from_conditions(
    conditions: Any,
    observed_names: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Infer required checks while preserving Mergify AND/OR semantics.

    Top-level conditions are ANDed. For an OR group, select the alternative
    whose requirements are already observable; otherwise keep only the first
    alternative. This prevents aliases such as `go-sdk`,
    `milvus-sdk-go`, and `ci-v2/go-sdk` from all becoming separate required
    checks when any one of them satisfies Mergify's `or`.
    """
    observed = {str(name).casefold() for name in observed_names or []}

    def collect(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            is_requirement, kind, name = _is_check_requirement(value)
            if not is_requirement:
                return []
            # Negated pending/failure guards are not success requirements.
            negated, _, _, _ = _condition_parts(value)
            if negated:
                return []
            return [name]
        if isinstance(value, list):
            names: list[str] = []
            seen: set[str] = set()
            for item in value:
                for name in collect(item):
                    folded = name.casefold()
                    if folded not in seen:
                        seen.add(folded)
                        names.append(name)
            return names
        if isinstance(value, dict):
            def grouped(item: Any) -> list[Any]:
                return item if isinstance(item, list) else [item]

            if "and" in value:
                names = []
                seen = set()
                for child in grouped(value["and"]):
                    for name in collect(child):
                        folded = name.casefold()
                        if folded not in seen:
                            seen.add(folded)
                            names.append(name)
                return names
            if "or" in value:
                alternatives = [collect(child) for child in grouped(value["or"])]

                def satisfied(names: list[str]) -> bool:
                    exact_names = [name for name in names if not name.startswith("re:")]
                    pattern_names = [name[3:] for name in names if name.startswith("re:")]
                    exact_ok = not exact_names or any(name.casefold() in observed for name in exact_names)
                    pattern_ok = not pattern_names or any(
                        re.search(pattern, observed_name)
                        for pattern in pattern_names
                        for observed_name in observed
                    )
                    return exact_ok and pattern_ok

                for alternative in alternatives:
                    if alternative and satisfied(alternative):
                        return alternative
                return next((alternative for alternative in alternatives if alternative), [])
            if "not" in value:
                return []
        return []

    names = collect(conditions)
    exact: list[str] = []
    patterns: list[str] = []
    for name in names:
        if name.startswith("re:"):
            patterns.append(name[3:])
        else:
            exact.append(name)
    return exact, patterns


def _unique_names(names: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for name in names:
        folded = name.casefold()
        if folded not in seen:
            seen.add(folded)
            result.append(name)
    return result


def _action_labels(action: Any, operation: str) -> list[str]:
    if not isinstance(action, dict):
        return []
    label_action = action.get("label")
    if not isinstance(label_action, dict):
        return []
    value = label_action.get(operation)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def extract_mergify_requirements(text: str, context: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
    """Infer CI requirements from Mergify's label/queue rule graph.

    Many Milvus repos do not put required checks directly on the queue rule.
    They first add `ci-passed` / `dco-passed` from check conditions, then queue
    when those labels exist. This function follows that graph and handles YAML
    anchors, `and`, `or`, `not`, exact checks/status contexts, and regex checks.
    """
    document = _load_mergify_document(text)
    if document is None:
        return [], []
    context = context or {}
    exact: list[str] = []
    patterns: list[str] = []
    required_labels = {"ci-passed"}
    rules = document.get("pull_request_rules") or []
    queue_rules = document.get("queue_rules") or []
    all_rules = [rule for rule in [*rules, *queue_rules] if isinstance(rule, dict)]

    # First collect labels whose presence is needed by a merge or queue rule.
    for rule in all_rules:
        actions = rule.get("actions")
        if not isinstance(actions, dict) or not ({"merge", "queue"} & set(actions)):
            continue
        # The helper above returns check names, so inspect raw conditions for labels.
        for condition in _walk_conditions(rule.get("conditions")):
            if not isinstance(condition, str):
                continue
            parts = _condition_parts(condition)
            if not parts:
                continue
            negated, key, operator, value = parts
            if not negated and key == "label" and operator == "=":
                required_labels.add(value)

    # Then collect CI requirements from any rule that adds one of those labels.
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        actions = rule.get("actions")
        added = _action_labels(actions, "add") if isinstance(actions, dict) else []
        if not set(added) & required_labels:
            continue
        conditions = rule.get("conditions")
        if not _condition_applicable(conditions, context):
            continue
        new_exact, new_patterns = _requirement_names_from_conditions(
            conditions, set(context.get("observed_names") or [])
        )
        exact.extend(new_exact)
        patterns.extend(new_patterns)

    # Direct requirements on merge/queue rules are authoritative even if they
    # do not use the label indirection.
    for rule in all_rules:
        actions = rule.get("actions")
        if not isinstance(actions, dict) or not ({"merge", "queue"} & set(actions)):
            continue
        conditions = rule.get("conditions")
        if not _condition_applicable(conditions, context):
            continue
        new_exact, new_patterns = _requirement_names_from_conditions(
            conditions, set(context.get("observed_names") or [])
        )
        exact.extend(new_exact)
        patterns.extend(new_patterns)

    return _unique_names(exact), _unique_names(patterns)


def extract_mergify_required_checks(
    text: str,
    context: dict[str, Any] | None = None,
) -> list[str]:
    """Extract concrete required check names; patterns are retained as strings."""
    exact_names, pattern_names = extract_mergify_requirements(text, context)
    names: list[str] = [*exact_names, *pattern_names]
    if names:
        return _unique_names(names)
    for section in ("pull_request_rules", "queue_rules"):
        lines = _section_lines(text, section)
        for start, end in _item_ranges(lines):
            item = lines[start:end]
            conditions: list[str] = []
            in_conditions = False
            condition_indent = -1
            merges = False
            if section == "queue_rules":
                # A queue rule's conditions are the requirements to enter that
                # merge queue, even when the rule has no local "merge:" action.
                merges = True
            for indent, value in item:
                if value == "conditions:":
                    in_conditions = True
                    condition_indent = indent
                    continue
                if in_conditions and indent <= condition_indent:
                    in_conditions = False
                if in_conditions and value.startswith("- "):
                    conditions.append(value[2:].strip())
                if re.match(r"^(merge|queue):(?:\s|$)", value):
                    merges = True
            if merges:
                names.extend(_condition_names(conditions))
    return _unique_names(names)


def snapshot(
    repo_full_name: str,
    number: int,
    viewer: str,
    required_checks: str | None,
) -> dict[str, Any]:
    owner, repo = repo_full_name.split("/", 1)
    cursor: str | None = None
    pr_info: dict[str, Any] | None = None
    all_threads: list[dict[str, Any]] = []
    while True:
        data = gh_graphql(
            THREAD_QUERY,
            {"owner": owner, "repo": repo, "number": number, "after": cursor},
        )
        pull = data["repository"]["pullRequest"]
        if pull is None:
            raise SystemExit(f"error: PR not found: {repo_full_name}#{number}")
        if pr_info is None:
            pr_info = pull
        connection = pull["reviewThreads"]
        for thread in connection["nodes"]:
            comments = thread["comments"]
            nodes = comments["nodes"]
            if comments["pageInfo"]["hasNextPage"]:
                nodes.extend(fetch_extra_comments(thread["id"], comments["pageInfo"]["endCursor"]))
            thread["comments"] = nodes
            all_threads.append(thread)
        if not connection["pageInfo"]["hasNextPage"]:
            break
        cursor = connection["pageInfo"]["endCursor"]

    if pr_info is None:
        raise SystemExit(f"error: PR response had no metadata: {repo_full_name}#{number}")
    pr_author = ((pr_info.get("author") or {}).get("login") or "")
    if not pr_author:
        raise SystemExit("error: PR snapshot has no author login")
    head_sha = pr_info["headRefOid"]
    base_branch = pr_info.get("baseRefName") or ""
    label_nodes = ((pr_info.get("labels") or {}).get("nodes") or [])
    file_nodes = ((pr_info.get("files") or {}).get("nodes") or [])
    labels = [str(item.get("name") or "") for item in label_nodes if item.get("name")]
    files = [str(item.get("path") or "") for item in file_nodes if item.get("path")]
    files_complete = not ((pr_info.get("files") or {}).get("pageInfo") or {}).get("hasNextPage", False)
    required_context = {
        "base_branch": base_branch,
        "labels": labels,
        "files": files,
        "files_complete": files_complete,
        "observed_names": [
            node.get("name") or node.get("context")
            for node in ((pr_info.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
            if node.get("name") or node.get("context")
        ],
    }

    required_spec = resolve_required_spec(
        owner, repo, base_branch, required_checks, required_context
    )
    required_names = required_spec["required_names"]
    required_patterns = required_spec["required_patterns"]
    required_source = required_spec["required_source"]

    check_payload: dict[str, Any] = {"check_runs": [], "status": {}}
    rollup = pr_info.get("statusCheckRollup")
    if isinstance(rollup, dict) and isinstance(rollup.get("contexts"), dict):
        check_payload["check_runs"] = [
            node for node in rollup["contexts"].get("nodes") or []
            if node.get("__typename") == "CheckRun"
        ]
        check_payload["status"] = {
            "state": rollup.get("state"),
            "contexts": [
                {
                    "context": node.get("context"),
                    "state": node.get("state"),
                    "target_url": node.get("targetUrl") or "",
                }
                for node in rollup["contexts"].get("nodes") or []
                if node.get("__typename") == "StatusContext"
            ],
        }
    else:
        try:
            check_payload = gh_rest(f"repos/{owner}/{repo}/commits/{head_sha}/check-runs")
        except subprocess.CalledProcessError:
            check_payload = {"check_runs": []}
        try:
            check_payload["status"] = gh_rest(f"repos/{owner}/{repo}/commits/{head_sha}/status")
        except subprocess.CalledProcessError:
            check_payload["status"] = {}

    checks: list[dict[str, Any]] = []
    for run in check_payload.get("check_runs", []):
        checks.append(
            {
                "id": run.get("id"),
                "name": run.get("name") or "",
                "status": run.get("status") or "",
                "conclusion": run.get("conclusion"),
                "app": (run.get("app") or {}).get("name") or "",
                "html_url": run.get("detailsUrl") or run.get("html_url") or "",
                "check_suite_id": (run.get("check_suite") or {}).get("id"),
                "required": (
                    (run.get("name") or "").casefold() in {name.casefold() for name in required_names}
                    or any(
                        re.search(pattern, run.get("name") or "")
                        for pattern in required_patterns
                    )
                ),
            }
        )

    contexts = check_payload.get("status", {}).get("contexts") or []
    status_contexts = [
        {
            "name": context.get("context") or "",
            "state": context.get("state") or "",
            "description": context.get("description") or "",
            "target_url": context.get("target_url") or "",
        }
        for context in contexts
    ]
    ci = conclusion_counts(required_names, checks, required_patterns, status_contexts)
    ci["required_names"] = required_names
    ci["required_patterns"] = required_patterns
    ci["required_source"] = required_source
    ci["required_unknown"] = required_source == "unknown"
    ci["status_state"] = check_payload.get("status", {}).get("state") or ""
    ci["status_contexts"] = status_contexts

    threads: list[dict[str, Any]] = []
    for thread in all_threads:
        comments = thread["comments"]
        if not comments:
            continue
        root = comments[0]
        root_original_commit_sha = ((root.get("originalCommit") or {}).get("oid") or "")
        author_replies = [
            {
                "url": comment["url"],
                "body": comment.get("body") or "",
                "body_sha256": body_sha256(comment.get("body")),
                "created_at": comment.get("createdAt"),
            }
            for comment in comments[1:]
            if ((comment.get("author") or {}).get("login") or "").casefold() == pr_author.casefold()
        ]
        threads.append(
            {
                **thread,
                "root_author": ((root.get("author") or {}).get("login") or ""),
                "root_author_is_self": (
                    ((root.get("author") or {}).get("login") or "").casefold() == pr_author.casefold()
                ),
                "root_body": root.get("body") or "",
                "root_body_sha256": body_sha256(root.get("body")),
                "root_created_at": root.get("createdAt"),
                "author_replies": author_replies,
                "root_comment_commit_sha": ((root.get("commit") or {}).get("oid") or ""),
                "root_original_commit_sha": root_original_commit_sha,
                "head_changed_since_comment": bool(
                    root_original_commit_sha and root_original_commit_sha != head_sha
                ),
            }
        )

    return {
        "version": 3,
        "repo": repo_full_name,
        "number": number,
        "pr_url": pr_info["url"],
        "state": pr_info["state"],
        "head_sha": head_sha,
        "base_branch": base_branch,
        "draft": bool(pr_info.get("isDraft")),
        "pr_author": pr_author,
        "viewer": viewer,
        "labels": labels,
        "files": files,
        "files_complete": files_complete,
        "threads": threads,
        "checks": checks,
        "ci": ci,
        "total_comments": len(threads),
        "closed_comments": sum(1 for thread in threads if thread["isResolved"]),
        "open_threads": sum(1 for thread in threads if not thread["isResolved"]),
    }


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument("--number", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--required-checks", help="comma-separated required check names (injected)")
    args = parser.parse_args()
    result = snapshot(args.repo, args.number, authenticated_login(), args.required_checks)
    write_json_atomic(args.output, result)
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "pr_url",
                    "head_sha",
                    "draft",
                    "total_comments",
                    "closed_comments",
                    "open_threads",
                    "ci",
                    "ci",
                )
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
