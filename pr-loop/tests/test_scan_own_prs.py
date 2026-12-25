#!/usr/bin/env python3
"""Fake-gh integration tests for pr-loop own-PR discovery."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNER = REPO_ROOT / "pr-loop" / "scripts" / "scan_own_prs.sh"


FAKE_GH = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
mode = os.environ.get("FAKE_SCAN_MODE", "default")
if args == ["auth", "status"]:
    raise SystemExit(0)
if args[:2] == ["api", "user"]:
    print("me")
    raise SystemExit(0)
if args[:2] != ["api", "--paginate"]:
    raise SystemExit(64)
endpoint = next(argument for argument in args if argument.startswith("/"))
if mode == "gh-failure":
    raise SystemExit(1)
if not endpoint.startswith("/repos/test/repo/pulls"):
    raise SystemExit(64)
if mode == "empty":
    print("[]")
    raise SystemExit(0)
pulls = [
    {
        "html_url": "https://github.com/test/repo/pull/1",
        "number": 1,
        "title": "Own PR",
        "user": {"login": "me"},
        "head": {"sha": "a" * 40},
        "base": {"repo": {"full_name": "test/repo"}},
        "state": "open",
        "created_at": "2026-12-25T08:00:00Z",
        "draft": False,
    },
    {
        "html_url": "https://github.com/test/repo/pull/2",
        "number": 2,
        "title": "Someone Else's PR",
        "user": {"login": "other"},
        "head": {"sha": "b" * 40},
        "base": {"repo": {"full_name": "test/repo"}},
        "state": "open",
        "created_at": "2026-12-25T08:00:00Z",
        "draft": True,
    },
    {
        "html_url": "https://github.com/test/repo/pull/3",
        "number": 3,
        "title": "Own Draft",
        "user": {"login": "me"},
        "head": {"sha": "c" * 40},
        "base": {"repo": {"full_name": "test/repo"}},
        "state": "open",
        "created_at": "2026-12-25T08:00:00Z",
        "draft": True,
    },
]
print(json.dumps(pulls))
raise SystemExit(0)
'''


class ScanOwnPrsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake_gh = self.bin / "gh"
        fake_gh.write_text(FAKE_GH, encoding="utf-8")
        fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_scanner(self, mode: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.update({"PATH": f"{self.bin}:{environment.get('PATH', '')}", "FAKE_SCAN_MODE": mode})
        output = self.root / f"{mode}.tsv"
        return subprocess.run(
            [str(SCANNER), "--repo", "test/repo", "--output", str(output)],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def test_only_own_prs_are_emitted(self) -> None:
        result = self.run_scanner("default")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = (self.root / "default.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "pr_url\tnumber\ttitle\tauthor\thead_sha\trepo\tstate\tcreated_at\tdraft")
        self.assertEqual(lines[1].split("\t")[1], "1")
        self.assertNotIn("pull/2", "\n".join(lines))

    def test_zero_prs_emits_header_only(self) -> None:
        result = self.run_scanner("empty")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = (self.root / "empty.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("pr_url\t"))

    def test_gh_failure_exits_nonzero(self) -> None:
        result = self.run_scanner("gh-failure")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error:", result.stderr)

    def test_invalid_repo_is_rejected(self) -> None:
        environment = os.environ.copy()
        environment.update({"PATH": f"{self.bin}:{environment.get('PATH', '')}"})
        result = subprocess.run(
            [str(SCANNER), "--repo", "invalid"],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid --repo", result.stderr)


if __name__ == "__main__":
    unittest.main()
