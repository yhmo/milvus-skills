#!/usr/bin/env python3
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import load_script


rerun = load_script("rerun_failed_ci")


def snapshot():
    return {
        "version": 3,
        "repo": "owner/repo",
        "head_sha": "b" * 40,
        "ci": {"required_names": ["build", "dco"], "required_patterns": []},
        "checks": [
            {"name": "build", "required": True, "conclusion": "FAILURE", "html_url": "https://github.com/owner/repo/actions/runs/123/job/456"},
            {"name": "dco", "required": True, "conclusion": "SUCCESS", "html_url": "https://github.com/owner/repo/actions/runs/124/job/457"},
            {"name": "lint", "required": False, "conclusion": "FAILURE", "html_url": "https://github.com/owner/repo/actions/runs/125/job/458"},
        ],
    }


class RerunFailedCiTests(unittest.TestCase):
    def test_failed_required_workflow_runs(self):
        failed = rerun.failed_required_check_runs(snapshot(), [])
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["run_id"], 123)
        self.assertEqual(failed[0]["job_id"], 456)

    def test_dry_run_and_state_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot_path = Path(directory) / "snapshot.json"
            state_path = Path(directory) / "state.json"
            snapshot_path.write_text(json.dumps(snapshot()), encoding="utf-8")
            with mock.patch("sys.argv", [
                "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                "--state", str(state_path), "--dry-run",
            ]):
                rerun.main()
            self.assertFalse(state_path.exists())

            with mock.patch.object(rerun, "gh_api", return_value=(True, "")), mock.patch(
                "sys.argv", [
                    "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                    "--state", str(state_path),
                ]
            ):
                rerun.main()
            state = json.loads(state_path.read_text())
            self.assertEqual(len(state["ciRerunAttempts"]), 1)
            self.assertEqual(state["ciRerunAttempts"][0]["run_id"], 123)

            # A second invocation must not rerun the same failed run for this head.
            with mock.patch.object(rerun, "gh_api") as api, mock.patch(
                "sys.argv", [
                    "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                    "--state", str(state_path),
                ]
            ):
                rerun.main()
            api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
