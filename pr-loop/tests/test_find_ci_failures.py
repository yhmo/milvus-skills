#!/usr/bin/env python3
"""Tests for pr-loop failed-CI location and log snippets."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import load_script


ci_module = load_script("find_ci_failures")


def make_snapshot() -> dict[str, Any]:
    return {
        "version": 3,
        "repo": "test/repo",
        "head_sha": "b" * 40,
        "checks": [
            {"id": 1, "name": "build", "conclusion": "success", "required": True, "check_suite_id": 9},
            {"id": 2, "name": "test", "conclusion": "failure", "required": True, "check_suite_id": 9},
            {"id": 3, "name": "lint", "conclusion": None, "required": True, "check_suite_id": 9},
            {"id": 4, "name": "extra", "conclusion": "failure", "required": False, "check_suite_id": 9},
        ],
        "ci": {"required_names": ["build", "test", "lint"], "required_patterns": []},
    }


class FindCiFailuresTests(unittest.TestCase):
    def test_failed_required_checks_filters(self) -> None:
        failed = ci_module.failed_required_checks(make_snapshot())
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["name"], "test")

    def test_failed_required_status_contexts_are_included(self) -> None:
        snapshot = make_snapshot()
        snapshot["checks"] = []
        snapshot["ci"]["status_contexts"] = [
            {"context": "build", "state": "FAILURE", "target_url": "https://jenkins.example/job/1"},
            {"context": "tide", "state": "PENDING", "target_url": ""},
        ]
        failed = ci_module.failed_required_checks(snapshot)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["name"], "build")
        self.assertEqual(failed[0]["source"], "status_context")

    def test_extract_snippets_bounds_context(self) -> None:
        lines = [
            "line one",
            "line two",
            "line three",
            "ERROR: build failed",
            "line five",
            "line six",
            "line seven",
            "line eight",
            "line nine",
        ]
        snippets = ci_module.extract_snippets(lines)
        self.assertEqual(len(snippets), 1)
        self.assertEqual(snippets[0]["line"], 4)
        self.assertIn("line two", snippets[0]["text"])
        self.assertIn("ERROR: build failed", snippets[0]["text"])
        self.assertIn("line nine", snippets[0]["text"])

    def test_extract_snippets_caps_at_three(self) -> None:
        lines = [f"ERROR: failure number {index}" for index in range(20)]
        snippets = ci_module.extract_snippets(lines)
        self.assertEqual(len(snippets), 3)

    def test_main_requires_version_3_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps({"version": 1}), encoding="utf-8")
            with mock.patch(
                "sys.argv", ["find_ci_failures.py", "--snapshot", str(path)]
            ):
                with self.assertRaises(SystemExit) as context:
                    ci_module.main()
            self.assertIn("must use version 3", str(context.exception))


if __name__ == "__main__":
    unittest.main()
