#!/usr/bin/env python3
"""Tests for pr-loop PR state snapshots (threads + CI)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from helpers import load_script


snapshot_module = load_script("pr_state_snapshot")


def make_pull() -> dict[str, Any]:
    return {
        "url": "https://github.com/test/repo/pull/1",
        "state": "OPEN",
        "headRefOid": "b" * 40,
        "isDraft": False,
        "baseRefName": "main",
        "author": {"login": "author"},
        "reviewThreads": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                {
                    "id": "reviewer-thread",
                    "isResolved": False,
                    "isOutdated": True,
                    "viewerCanReply": True,
                    "viewerCanResolve": True,
                    "path": "src/a.rs",
                    "line": 10,
                    "originalLine": 8,
                    "comments": {
                        "nodes": [
                            {
                                "databaseId": 1,
                                "author": {"login": "reviewer"},
                                "body": "Root finding",
                                "createdAt": "2026-12-25T08:00:00Z",
                                "url": "root",
                                "commit": {"oid": "a" * 40},
                                "originalCommit": {"oid": "a" * 40},
                            },
                            {
                                "databaseId": 2,
                                "author": {"login": "author"},
                                "body": "Fixed it",
                                "createdAt": "2026-12-25T08:01:00Z",
                                "url": "reply",
                                "commit": {"oid": "b" * 40},
                                "originalCommit": {"oid": "b" * 40},
                            },
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                },
                {
                    "id": "self-thread",
                    "isResolved": False,
                    "isOutdated": False,
                    "viewerCanReply": True,
                    "viewerCanResolve": True,
                    "path": "src/b.rs",
                    "line": 5,
                    "originalLine": 5,
                    "comments": {
                        "nodes": [
                            {
                                "databaseId": 3,
                                "author": {"login": "author"},
                                "body": "my own comment",
                                "createdAt": "2026-12-25T08:02:00Z",
                                "url": "self-root",
                                "commit": {"oid": "b" * 40},
                                "originalCommit": {"oid": "b" * 40},
                            }
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                },
            ],
        },
    }


class PrStateSnapshotTests(unittest.TestCase):
    def test_conclusion_counts_honor_required_names(self) -> None:
        checks = [
            {"name": "build", "conclusion": "success"},
            {"name": "test", "conclusion": "failure"},
            {"name": "lint", "conclusion": None},
            {"name": "unrequired", "conclusion": "failure"},
        ]
        result = snapshot_module.conclusion_counts(["build", "test", "lint"], checks)
        self.assertEqual(result["required_total"], 3)
        self.assertEqual(result["required_passed"], 1)
        self.assertEqual(result["required_failed"], 1)
        self.assertEqual(result["required_pending"], 1)

    def test_snapshot_keeps_all_threads_and_records_ci(self) -> None:
        checks_payload = {
            "check_runs": [
                {
                    "id": 1,
                    "name": "build",
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"name": "GitHub Actions"},
                    "html_url": "https://example.com/run",
                    "check_suite": {"id": 9},
                },
                {
                    "id": 2,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "failure",
                    "app": {"name": "GitHub Actions"},
                    "html_url": "https://example.com/run2",
                    "check_suite": {"id": 9},
                },
            ]
        }
        status_payload = {"state": "failure", "contexts": [{"context": "old-ci", "state": "failure"}]}

        original_graphql = snapshot_module.gh_graphql
        original_rest = snapshot_module.gh_rest
        original_required = snapshot_module.resolve_required_spec
        original_login = snapshot_module.authenticated_login
        snapshot_module.gh_graphql = lambda query, fields: {
            "repository": {"pullRequest": make_pull()}
        }
        snapshot_module.gh_rest = lambda endpoint: (
            checks_payload if endpoint.endswith("/check-runs") else status_payload
        )
        snapshot_module.resolve_required_spec = lambda owner, repo, base, injected, context: {
            "required_names": ["build", "test"],
            "required_patterns": [],
            "required_source": "injected" if injected else "branch_protection",
        }
        snapshot_module.authenticated_login = lambda: "author"
        try:
            result = snapshot_module.snapshot("test/repo", 1, "author", None)
        finally:
            snapshot_module.gh_graphql = original_graphql
            snapshot_module.gh_rest = original_rest
            snapshot_module.resolve_required_spec = original_required
            snapshot_module.authenticated_login = original_login

        self.assertEqual(result["version"], 3)
        self.assertEqual(result["total_comments"], 2)
        self.assertEqual(result["open_threads"], 2)
        self.assertEqual({thread["id"] for thread in result["threads"]}, {"reviewer-thread", "self-thread"})
        reviewer = next(thread for thread in result["threads"] if thread["id"] == "reviewer-thread")
        self.assertTrue(reviewer["head_changed_since_comment"])
        self.assertFalse(reviewer["root_author_is_self"])
        self.assertEqual(reviewer["author_replies"][0]["url"], "reply")
        self.assertEqual(
            reviewer["root_body_sha256"],
            snapshot_module.body_sha256("Root finding"),
        )
        self_thread = next(thread for thread in result["threads"] if thread["id"] == "self-thread")
        self.assertTrue(self_thread["root_author_is_self"])
        self.assertEqual(result["ci"]["required_total"], 2)
        self.assertEqual(result["ci"]["required_passed"], 1)
        self.assertEqual(result["ci"]["required_failed"], 1)
        self.assertEqual(result["ci"]["required_source"], "branch_protection")
        self.assertEqual(len(result["checks"]), 2)
        self.assertTrue(result["checks"][0]["required"])
        self.assertEqual(result["ci"]["status_contexts"][0]["name"], "old-ci")

    def test_extract_mergify_required_checks(self) -> None:
        text = """
pull_request_rules:
  - name: backport
    conditions:
      - base=master
      - check-success=Optional Backport CI
    actions:
      backport:
        branches: []
  - name: merge
    conditions:
      - base=master
      - -draft
      - check-success=Build Linux
      - "check-success=Test Java"
      - check-success~=^Regex CI$
    actions:
      merge:
        strict: smart
queue_rules:
  - name: default
    conditions:
      - check-success=Required Queue Check
      - approved-reviews-by>=2
"""
        self.assertEqual(
            snapshot_module.extract_mergify_required_checks(text),
            ["Build Linux", "Test Java", "Required Queue Check"],
        )

    def test_extract_mergify_label_graph_requirements(self) -> None:
        text = """
pull_request_rules:
  - name: add dco
    conditions:
      - base=main
      - check-success=DCO
    actions:
      label:
        add: [dco-passed]
  - name: add ci
    conditions:
      - base=main
      - files~=^(?!doc/).+
      - check-success=Build Linux
      - check-success~=^Test .*
      - status-success=Codecov
    actions:
      label:
        add: [ci-passed]
  - name: queue
    conditions:
      - base=main
      - label=dco-passed
      - label=ci-passed
    actions:
      queue: {}
"""
        exact, patterns = snapshot_module.extract_mergify_requirements(text, {
            "base_branch": "main", "labels": [], "files": ["src/a.java"], "files_complete": True,
        })
        self.assertEqual(set(exact), {"DCO", "Build Linux", "Codecov"})
        self.assertEqual(patterns, ["^Test .*"])

        exact, patterns = snapshot_module.extract_mergify_requirements(text, {
            "base_branch": "main", "labels": [], "files": ["doc/a.md"], "files_complete": True,
        })
        self.assertEqual(exact, ["DCO"])
        self.assertEqual(patterns, [])

    def test_mergify_or_conditions_are_evaluated_as_or(self) -> None:
        text = """
pull_request_rules:
  - name: add ci
    conditions:
      - or:
        - base=main
        - base=3.0
      - check-success=Build Linux
    actions:
      label:
        add: [ci-passed]
  - name: queue
    conditions:
      - label=ci-passed
    actions:
      queue: {}
"""
        exact, _ = snapshot_module.extract_mergify_requirements(text, {
            "base_branch": "3.0", "labels": [], "files": ["a.c"], "files_complete": True,
        })
        self.assertEqual(exact, ["Build Linux"])

    def test_mergify_status_aliases_are_alternatives(self) -> None:
        text = """
shared: &GO_SDK
  - status-success=go-sdk
  - status-success=milvus-sdk-go
  - status-success=ci-v2/go-sdk
pull_request_rules:
  - name: add ci
    conditions:
      - base=3.0
      - or: *GO_SDK
    actions:
      label:
        add: [ci-passed]
"""
        exact, _ = snapshot_module.extract_mergify_requirements(text, {
            "base_branch": "3.0", "labels": [], "files": ["a.go"], "files_complete": True,
            "observed_names": ["ci-v2/go-sdk"],
        })
        self.assertEqual(exact, ["ci-v2/go-sdk"])

        exact, _ = snapshot_module.extract_mergify_requirements(text, {
            "base_branch": "3.0", "labels": [], "files": ["a.go"], "files_complete": True,
            "observed_names": [],
        })
        self.assertEqual(exact, ["go-sdk"])

    def test_write_json_atomic_creates_valid_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            snapshot_module.write_json_atomic(path, {"version": 3, "ok": True})
            self.assertEqual(path.read_text(encoding="utf-8").strip().endswith("}"), True)


if __name__ == "__main__":
    unittest.main()
