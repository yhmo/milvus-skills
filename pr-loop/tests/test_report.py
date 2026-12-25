#!/usr/bin/env python3
"""Tests for pr-loop report lifecycle."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from helpers import load_script


report = load_script("report")


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_cwd = Path.cwd()
        os.chdir(self.temp_dir.name)

    def tearDown(self) -> None:
        os.chdir(self.original_cwd)
        self.temp_dir.cleanup()

    def test_new_add_replace_remove_and_finalize(self) -> None:
        path = report.new_report()
        self.assertTrue(path.read_text(encoding="utf-8").endswith(report.INCOMPLETE_MARKER + "\n"))
        url = "https://github.com/owner/repo/pull/1"
        report.append_row(path, url, "comments", "2->1", "1->1", 1, "a" * 40)
        with self.assertRaises(SystemExit):
            report.append_row(path, url, "comments", "2->1", "1->1", 1, "a" * 40)
        report.replace_row(path, url, "clean", "2->0", "1->0", 2, "b" * 40)
        report.append_row(path, "https://github.com/owner/repo/pull/2", "ci", "0->0", "1->0", 1, "c" * 40)
        report.remove_row(path, "https://github.com/owner/repo/pull/2")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rows = report.list_rows(path, as_json=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "clean")
        self.assertEqual(rows[0]["round"], 2)
        self.assertTrue(output.getvalue().strip())
        report.finalize_report(path)
        with self.assertRaises(SystemExit):
            report.append_row(path, "https://github.com/owner/repo/pull/3", "clean", "0->0", "0->0", 1, "d" * 40)
        self.assertIn(report.COMPLETE_MARKER, path.read_text(encoding="utf-8"))

    def test_resume_uses_incomplete_and_rejects_bad_input(self) -> None:
        incomplete = report.new_report()
        completed = report.new_report()
        report.finalize_report(completed)
        self.assertEqual(report.resume_report(), incomplete)
        with self.assertRaises(SystemExit):
            report.append_row(incomplete, "https://github.com/o/r/pull/1", "bogus", "1->1", "1->1", 1, "a" * 40)
        with self.assertRaises(SystemExit):
            report.append_row(incomplete, "https://github.com/o/r/pull/1", "clean", "x", "1->1", 1, "a" * 40)
        with self.assertRaises(SystemExit):
            report.append_row(incomplete, "https://github.com/o/r/pull/1", "clean", "1->1", "1->1", -1, "a" * 40)

    def test_explicit_output_dir_keeps_current_repository_clean(self) -> None:
        repository_dir = Path.cwd()
        report_dir = repository_dir / ".pr-loop-temporary-reports"
        path = report.new_report(report_dir)
        self.assertEqual(path.parent, report_dir.resolve())
        self.assertTrue(path.exists())
        self.assertEqual(report.resume_report(report_dir), path)
        report.finalize_report(path)
        self.assertFalse(list(repository_dir.glob("prloop_*.md")))

    def test_status_signal(self) -> None:
        empty = report.new_report()
        self.assertEqual(report.compute_status(empty), "converged")
        path = report.new_report()
        report.append_row(path, "https://github.com/o/r/pull/1", "ci-running", "0->0", "0->1", 1, "a" * 40)
        self.assertEqual(report.compute_status(path), "pending")
        report.replace_row(path, "https://github.com/o/r/pull/1", "clean", "0->0", "1->1", 2, "b" * 40)
        self.assertEqual(report.compute_status(path), "converged")
        report.append_row(path, "https://github.com/o/r/pull/2", "comments", "1->1", "1->1", 1, "c" * 40)
        self.assertEqual(report.compute_status(path), "pending")
        self.assertEqual(report.compute_status(path, override="needs-human"), "needs-human")
        with self.assertRaises(SystemExit):
            report.compute_status(path, override="bogus")
        drafts = report.new_report()
        report.append_row(drafts, "https://github.com/o/r/pull/9", "draft", "0->0", "0->0", 1, "d" * 40)
        self.assertEqual(report.compute_status(drafts), "converged")


if __name__ == "__main__":
    unittest.main()
