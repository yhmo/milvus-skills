#!/usr/bin/env python3
"""Validate a pr-loop decision and safely apply its thread mutation as the PR author."""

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


LIVE_QUERY = r"""
query($owner:String!,$repo:String!,$number:Int!,$id:ID!){
  viewer{login}
  repository(owner:$owner,name:$repo){
    pullRequest(number:$number){
      url state headRefOid author{login}
    }
  }
  node(id:$id){
    ... on PullRequestReviewThread{
      id isResolved viewerCanReply viewerCanResolve path
      comments(first:100){
        pageInfo{hasNextPage endCursor}
        nodes{
          databaseId author{login} body createdAt url
          originalCommit{oid}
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
          originalCommit{oid}
        }
      }
    }
  }
}
"""

RESOLVE_MUTATION = r"""
mutation($id:ID!){
  resolveReviewThread(input:{threadId:$id}){
    thread{id isResolved}
  }
}
"""

FIXED_ACKNOWLEDGEMENT = "The issue is confirmed fixed."
RESOLVING_ACKNOWLEDGEMENT = "The issue is confirmed fixed. Resolving this conversation."
HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
DECISION_FIELDS = {
    "version",
    "pr_url",
    "thread_id",
    "head_sha",
    "decision",
    "root_original_commit_sha",
    "root_body_sha256",
    "reply_body",
    "evidence",
    "inspected_paths",
}


def normalize_body(body: Any) -> str:
    if not isinstance(body, str):
        return ""
    return " ".join(body.casefold().split())


def is_fixed_acknowledgement(body: Any) -> bool:
    normalized = normalize_body(body)
    if re.fullmatch(
        r"(?:the|this) issue is confirmed fixed[.!]?(?: resolving this conversation[.!]?)?",
        normalized,
    ) is not None:
        return True
    return "issue is confirmed fixed" in normalized


def body_sha256(body: Any) -> str:
    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_english_comment(body: str) -> None:
    """Reject non-ASCII GitHub replies; PR-facing comments are English-only."""
    if not body.isascii():
        raise SystemExit("error: GitHub-facing replies must be English ASCII text")


def load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"error: cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise SystemExit(f"error: {path} must contain a JSON object")
    return value


def graphql(query: str, fields: dict[str, Any]) -> dict[str, Any]:
    command = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in fields.items():
        flag = "-F" if isinstance(value, int) else "-f"
        command.extend([flag, f"{key}={value}"])
    completed = subprocess.run(command, check=True, text=True, capture_output=True)
    payload = json.loads(completed.stdout)
    if payload.get("errors"):
        raise SystemExit(f"GraphQL error: {payload['errors']}")
    return payload["data"]


def complete_comments(thread_id: str, connection: dict[str, Any]) -> list[dict[str, Any]]:
    comments = list(connection["nodes"])
    page_info = connection["pageInfo"]
    cursor = page_info["endCursor"] if page_info["hasNextPage"] else None
    while cursor:
        data = graphql(COMMENTS_QUERY, {"id": thread_id, "after": cursor})
        connection = data["node"]["comments"]
        comments.extend(connection["nodes"])
        page_info = connection["pageInfo"]
        cursor = page_info["endCursor"] if page_info["hasNextPage"] else None
    return comments


def post_reply(repo_full: str, number: int, root_comment_id: int, author: str, body: str) -> dict[str, Any]:
    endpoint = f"repos/{repo_full}/pulls/{number}/comments/{root_comment_id}/replies"
    completed = subprocess.run(
        ["gh", "api", endpoint, "-X", "POST", "-f", f"body={body}"],
        check=True,
        text=True,
        capture_output=True,
    )
    reply = json.loads(completed.stdout)
    reply_author = ((reply.get("user") or {}).get("login") or "").lower()
    if reply_author != author.lower():
        raise SystemExit("error: reply was not posted by the configured PR author")
    if (reply.get("body") or "").strip() != body:
        raise SystemExit("error: GitHub did not preserve the reply body")
    if reply.get("in_reply_to_id") != root_comment_id:
        raise SystemExit("error: reply did not attach to the intended review thread")
    if not nonempty(reply.get("html_url")):
        raise SystemExit("error: reply response has no URL")
    return reply


def write_result(path: Path | None, value: dict[str, Any]) -> None:
    if path is None:
        return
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
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--decision", type=Path, required=True)
    parser.add_argument("--result", type=Path, help="durable JSON result output")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--allow-resolve",
        action="store_true",
        help="explicitly permit resolution; omit it for assisted/rebuttal-only passes",
    )
    args = parser.parse_args()

    snapshot = load_object(args.snapshot)
    decision = load_object(args.decision)
    if snapshot.get("version") != 3:
        raise SystemExit("error: snapshot must use version 3")
    if decision.get("version") != 3 or set(decision) != DECISION_FIELDS:
        raise SystemExit("error: decision must use the exact version-3 schema")

    decision_kind = decision.get("decision")
    if decision_kind not in {"fixed", "rebuttal"}:
        raise SystemExit("error: unsupported decision")
    reply_body = decision.get("reply_body")
    if decision_kind == "rebuttal":
        if not nonempty(reply_body):
            raise SystemExit("error: rebuttal requires reply_body")
    elif reply_body is not None:
        if not nonempty(reply_body):
            raise SystemExit("error: fixed reply_body must be a non-empty string when provided")
        if "issue is confirmed fixed" not in normalize_body(reply_body):
            raise SystemExit("error: fixed reply_body must contain a fixed confirmation")
    if not nonempty(decision.get("evidence")):
        raise SystemExit("error: decision evidence is required")
    paths = decision.get("inspected_paths")
    if not isinstance(paths, list) or not paths or not all(nonempty(path) for path in paths):
        raise SystemExit("error: inspected_paths must be a non-empty string list")
    if decision.get("pr_url") != snapshot.get("pr_url") or decision.get("head_sha") != snapshot.get("head_sha"):
        raise SystemExit("error: decision does not match the snapshot PR/head")

    threads = {thread["id"]: thread for thread in snapshot.get("threads", [])}
    thread_id = decision["thread_id"]
    thread = threads.get(thread_id)
    if thread is None:
        raise SystemExit("error: decision thread is not present in the snapshot")
    if thread.get("isResolved"):
        raise SystemExit("error: thread was already resolved in the snapshot")
    if decision.get("root_original_commit_sha") != thread.get("root_original_commit_sha"):
        raise SystemExit("error: decision root commit does not match the snapshot")
    if decision.get("root_body_sha256") != thread.get("root_body_sha256"):
        raise SystemExit("error: decision root body hash does not match the snapshot")
    if not HEX_SHA256.fullmatch(str(decision.get("root_body_sha256", ""))):
        raise SystemExit("error: decision root body hash is invalid")

    if decision_kind == "fixed":
        original_sha = thread.get("root_original_commit_sha") or ""
        if original_sha and original_sha == snapshot.get("head_sha"):
            raise SystemExit("error: snapshot head is unchanged since the comment; a fix cannot be confirmed")

    repo_full = snapshot["repo"]
    owner, repo = repo_full.split("/", 1)
    number = int(snapshot["number"])
    live = graphql(LIVE_QUERY, {"owner": owner, "repo": repo, "number": number, "id": thread_id})
    pull = live["repository"]["pullRequest"]
    live_thread = live["node"]
    if pull is None or live_thread is None:
        raise SystemExit("error: live PR or thread no longer exists")
    if pull["state"] != "OPEN":
        raise SystemExit("error: PR is no longer open")
    if pull["headRefOid"] != decision["head_sha"]:
        raise SystemExit("error: PR head changed after evaluation")
    if live_thread.get("path") != thread.get("path"):
        raise SystemExit("error: live thread path changed after evaluation")

    pr_author = ((pull.get("author") or {}).get("login") or "")
    viewer = ((live.get("viewer") or {}).get("login") or "")
    if not pr_author or viewer.lower() != pr_author.lower():
        raise SystemExit(f"error: authenticated viewer {viewer!r} is not the PR author {pr_author!r}")
    if snapshot.get("pr_author", "").lower() != pr_author.lower():
        raise SystemExit("error: live PR author differs from the snapshot")

    if live_thread["isResolved"]:
        result = {
            "thread_id": thread_id,
            "accepted": False,
            "resolved": True,
            "already_resolved": True,
        }
        print(json.dumps(result, sort_keys=True))
        write_result(args.result, result)
        return

    can_reply = live_thread.get("viewerCanReply") is True
    can_resolve = live_thread.get("viewerCanResolve") is True
    comments = complete_comments(thread_id, live_thread["comments"])
    if not comments:
        raise SystemExit("error: live thread has no comments")
    root = comments[0]
    if body_sha256(root.get("body")) != decision.get("root_body_sha256"):
        raise SystemExit("error: root comment body changed after evaluation")
    if ((root.get("originalCommit") or {}).get("oid") or "") != decision.get("root_original_commit_sha"):
        raise SystemExit("error: live root original commit changed after evaluation")

    viewer_comments = [
        comment
        for comment in comments[1:]
        if ((comment.get("author") or {}).get("login") or "").lower() == viewer.lower()
    ]
    if decision_kind == "fixed":
        reply_text = (
            str(reply_body).strip()
            if nonempty(reply_body)
            else (RESOLVING_ACKNOWLEDGEMENT if can_resolve and args.allow_resolve else FIXED_ACKNOWLEDGEMENT)
        )
        existing_reply = next(
            (comment for comment in viewer_comments if is_fixed_acknowledgement(comment.get("body"))),
            None,
        )
    else:
        reply_text = str(reply_body).strip()
        existing_reply = next(
            (comment for comment in viewer_comments if normalize_body(comment.get("body")) == normalize_body(reply_text)),
            None,
        )

    validate_english_comment(reply_text)

    should_resolve = decision_kind == "fixed" and can_resolve and args.allow_resolve
    if not can_reply and not should_resolve:
        raise SystemExit("error: viewer cannot perform the required reply or resolution")
    existing_reply = existing_reply if can_reply else None

    if args.dry_run:
        action = "reply_only"
        if should_resolve:
            action = "reply_and_resolve" if can_reply else "resolve_only"
        result = {
            "thread_id": thread_id,
            "accepted": False,
            "eligible": True,
            "dry_run": True,
            "decision": decision_kind,
            "viewer_can_reply": can_reply,
            "viewer_can_resolve": can_resolve,
            "action": action,
            "would_post_reply": can_reply and existing_reply is None,
            "reply": reply_text if can_reply else None,
        }
        print(json.dumps(result, sort_keys=True))
        write_result(args.result, result)
        return

    reply_url = None
    if can_reply and existing_reply is None:
        root_comment_id = comments[0].get("databaseId")
        if not isinstance(root_comment_id, int) or root_comment_id <= 0:
            raise SystemExit("error: root review comment has no REST database ID")
        posted = post_reply(repo_full, number, root_comment_id, viewer, reply_text)
        reply_url = posted["html_url"]
    elif existing_reply is not None:
        reply_url = existing_reply["url"]

    if not should_resolve:
        result = {
            "thread_id": thread_id,
            "accepted": True,
            "decision": decision_kind,
            "resolved": False,
            "reply_only": True,
            "reply_url": reply_url,
            "reply_reused": existing_reply is not None,
        }
        print(json.dumps(result, sort_keys=True))
        write_result(args.result, result)
        return

    result = graphql(RESOLVE_MUTATION, {"id": thread_id})
    resolved = result["resolveReviewThread"]["thread"]
    if not resolved or resolved.get("isResolved") is not True:
        raise SystemExit("error: GitHub did not confirm thread resolution")
    result = {
        "thread_id": thread_id,
        "accepted": True,
        "decision": decision_kind,
        "resolved": True,
        "already_resolved": False,
        "reply_url": reply_url,
        "reply_reused": existing_reply is not None,
    }
    print(json.dumps(result, sort_keys=True))
    write_result(args.result, result)


if __name__ == "__main__":
    main()
