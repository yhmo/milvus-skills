#!/usr/bin/env python3
"""Tests for guarded pr-loop thread mutations as the PR author."""

from __future__ import annotations

import hashlib
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import load_script


resolver = load_script("resolve_thread")


HEAD = "b" * 40
ORIGINAL = "a" * 40
ROOT_BODY = "Root finding in src/a.rs"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def make_snapshot(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "version": 3,
        "repo": "test/repo",
        "number": 1,
        "pr_url": "https://github.com/test/repo/pull/1",
        "state": "OPEN",
        "head_sha": HEAD,
        "pr_author": "author",
        "viewer": "author",
        "threads": [
            {
                "id": "thread",
                "isResolved": False,
                "path": "src/a.rs",
                "root_author": "reviewer",
                "root_body": ROOT_BODY,
                "root_body_sha256": sha(ROOT_BODY),
                "root_created_at": "2026-12-25T08:00:00Z",
                "root_original_commit_sha": ORIGINAL,
                "author_replies": [],
                "head_changed_since_comment": True,
            }
        ],
    }
    value.update(overrides)
    return value


def make_decision(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "version": 3,
        "pr_url": "https://github.com/test/repo/pull/1",
        "thread_id": "thread",
        "head_sha": HEAD,
        "decision": "rebuttal",
        "root_original_commit_sha": ORIGINAL,
        "root_body_sha256": sha(ROOT_BODY),
        "reply_body": "The current head still permits the original failure.",
        "evidence": "The current implementation still reaches the failing branch.",
        "inspected_paths": ["src/a.rs"],
    }
    value.update(overrides)
    return value


def live_payload(*, can_resolve: bool = False, viewer: str = "author",
                 head: str = HEAD, root_body: str = ROOT_BODY,
                 root_original: str = ORIGINAL, resolved: bool = False,
                 viewer_comments: list[str] | None = None) -> dict[str, Any]:
    comments: list[dict[str, Any]] = [
        {
            "databaseId": 1,
            "author": {"login": "reviewer"},
            "body": root_body,
            "createdAt": "2026-12-25T08:00:00Z",
            "url": "root",
            "originalCommit": {"oid": root_original},
        },
    ]
    for index, body in enumerate(viewer_comments or []):
        comments.append(
            {
                "databaseId": 100 + index,
                "author": {"login": viewer},
                "body": body,
                "createdAt": "2026-12-25T08:06:00Z",
                "url": f"self-{index}",
                "originalCommit": None,
            }
        )
    return {
        "viewer": {"login": viewer},
        "repository": {
            "pullRequest": {
                "url": "https://github.com/test/repo/pull/1",
                "state": "OPEN",
                "headRefOid": head,
                "author": {"login": "author"},
            }
        },
        "node": {
            "id": "thread",
            "isResolved": resolved,
            "viewerCanReply": True,
            "viewerCanResolve": can_resolve,
            "path": "src/a.rs",
            "comments": {"nodes": comments, "pageInfo": {"hasNextPage": False, "endCursor": None}},
        },
    }


class ResolveThreadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.snapshot_path = self.root / "snapshot.json"
        self.decision_path = self.root / "decision.json"
        self.result_path = self.root / "result.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_resolver(
        self,
        snapshot: dict[str, Any],
        decision: dict[str, Any],
        live: dict[str, Any],
        posted: list[str],
        allow_resolve: bool = False,
    ) -> dict[str, Any]:
        argv = [
            "resolve_thread.py",
            "--snapshot",
            str(self.snapshot_path),
            "--decision",
            str(self.decision_path),
            "--result",
            str(self.result_path),
        ]
        if allow_resolve:
            argv.append("--allow-resolve")
        self.snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
        self.decision_path.write_text(json.dumps(decision), encoding="utf-8")

        def fake_graphql(query: str, fields: dict[str, Any]) -> dict[str, Any]:
            if query == resolver.LIVE_QUERY:
                return live
            if query == resolver.RESOLVE_MUTATION:
                live["node"]["isResolved"] = True
                return {
                    "resolveReviewThread": {
                        "thread": {"id": fields["id"], "isResolved": True}
                    }
                }
            raise AssertionError(f"unexpected GraphQL query: {query[:40]}")

        def fake_post(*args: Any) -> dict[str, Any]:
            body = args[-1]
            posted.append(body)
            return {
                "html_url": "posted-reply",
                "in_reply_to_id": 1,
                "body": body,
            }

        with mock.patch.object(resolver, "graphql", fake_graphql), mock.patch.object(
            resolver, "post_reply", fake_post
        ), mock.patch(
            "sys.argv",
            argv,
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                resolver.main()
        return json.loads(self.result_path.read_text(encoding="utf-8"))

    def test_rebuttal_posts_and_does_not_resolve(self) -> None:
        posted: list[str] = []
        result = self.run_resolver(make_snapshot(), make_decision(), live_payload(), posted)
        self.assertEqual(posted, [make_decision()["reply_body"]])
        self.assertTrue(result["accepted"])
        self.assertFalse(result["resolved"])
        self.assertTrue(result["reply_only"])

    def test_rebuttal_rejects_non_english_comment(self) -> None:
        decision = make_decision(reply_body="已在 90be828 修复。")
        posted: list[str] = []
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(make_snapshot(), decision, live_payload(), posted)
        self.assertIn("English ASCII", str(context.exception))
        self.assertEqual(posted, [])

    def test_rebuttal_is_idempotent_for_exact_body(self) -> None:
        posted: list[str] = []
        body = make_decision()["reply_body"]
        result = self.run_resolver(
            make_snapshot(), make_decision(), live_payload(viewer_comments=[body]), posted
        )
        self.assertEqual(posted, [])
        self.assertTrue(result["accepted"])
        self.assertTrue(result["reply_reused"])

    def test_fixed_resolves_when_permitted(self) -> None:
        posted: list[str] = []
        result = self.run_resolver(
            make_snapshot(),
            make_decision(decision="fixed", reply_body=None),
            live_payload(can_resolve=True),
            posted,
            allow_resolve=True,
        )
        self.assertEqual(posted, ["The issue is confirmed fixed. Resolving this conversation."])
        self.assertTrue(result["accepted"])
        self.assertTrue(result["resolved"])

    def test_fixed_does_not_resolve_without_explicit_gate(self) -> None:
        posted: list[str] = []
        result = self.run_resolver(
            make_snapshot(),
            make_decision(decision="fixed", reply_body=None),
            live_payload(can_resolve=True),
            posted,
        )
        self.assertEqual(posted, ["The issue is confirmed fixed."])
        self.assertTrue(result["accepted"])
        self.assertFalse(result["resolved"])
        self.assertTrue(result["reply_only"])

    def test_fixed_without_head_change_is_rejected(self) -> None:
        snapshot = make_snapshot()
        snapshot["threads"][0]["root_original_commit_sha"] = HEAD
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(
                snapshot,
                make_decision(decision="fixed", reply_body=None, root_original_commit_sha=HEAD),
                live_payload(can_resolve=True, root_original=HEAD),
                [],
            )
        self.assertIn("unchanged since the comment", str(context.exception))

    def test_viewer_must_be_pr_author(self) -> None:
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(
                make_snapshot(),
                make_decision(),
                live_payload(viewer="someone-else"),
                [],
            )
        self.assertIn("is not the PR author", str(context.exception))

    def test_head_change_after_evaluation_is_rejected(self) -> None:
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(
                make_snapshot(),
                make_decision(),
                live_payload(head="c" * 40),
                [],
            )
        self.assertIn("head changed after evaluation", str(context.exception))

    def test_edited_root_is_rejected(self) -> None:
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(
                make_snapshot(),
                make_decision(),
                live_payload(root_body="edited body"),
                [],
            )
        self.assertIn("root comment body changed", str(context.exception))

    def test_fixed_with_custom_confirmation_posts_and_resolves(self) -> None:
        posted: list[str] = []
        body = "Fixed in deadbeef. The issue is confirmed fixed. Resolving this conversation."
        result = self.run_resolver(
            make_snapshot(),
            make_decision(decision="fixed", reply_body=body),
            live_payload(can_resolve=True),
            posted,
            allow_resolve=True,
        )
        self.assertEqual(posted, [body])
        self.assertTrue(result["accepted"])
        self.assertTrue(result["resolved"])

    def test_fixed_custom_confirmation_is_idempotent(self) -> None:
        posted: list[str] = []
        body = "Fixed in deadbeef. The issue is confirmed fixed. Resolving this conversation."
        result = self.run_resolver(
            make_snapshot(),
            make_decision(decision="fixed", reply_body=body),
            live_payload(can_resolve=True, viewer_comments=[body]),
            posted,
            allow_resolve=True,
        )
        self.assertEqual(posted, [])
        self.assertTrue(result["reply_reused"])
        self.assertTrue(result["resolved"])

    def test_fixed_reply_without_confirmation_is_rejected(self) -> None:
        with self.assertRaises(SystemExit) as context:
            self.run_resolver(
                make_snapshot(),
                make_decision(decision="fixed", reply_body="Fixed it."),
                live_payload(can_resolve=True),
                [],
            )
        self.assertIn("fixed confirmation", str(context.exception))


if __name__ == "__main__":
    unittest.main()
