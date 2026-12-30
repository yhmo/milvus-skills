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


def jenkins_snapshot():
    return {
        "version": 3,
        "repo": "owner/repo",
        "number": 123,
        "head_sha": "c" * 40,
        "ci": {
            "required_names": ["ci-v2/go-sdk"],
            "required_patterns": [],
            "status_contexts": [
                {
                    "name": "ci-v2/go-sdk",
                    "state": "FAILURE",
                    "target_url": "https://jenkins-milvus-ci.milvus.io/job/team/job/build/27821/pipeline-overview/",
                },
                {
                    "name": "ci-v2/e2e",
                    "state": "PENDING",
                    "target_url": "https://jenkins-milvus-ci.milvus.io/job/team/job/e2e/1/",
                },
            ],
        },
    }


class RerunFailedCiTests(unittest.TestCase):
    def test_failed_required_workflow_runs(self):
        failed = rerun.failed_required_workflow_runs(snapshot(), [])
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
                "--state", str(state_path), "--cause", "infra", "--dry-run",
            ]):
                rerun.main()
            self.assertFalse(state_path.exists())

            with mock.patch.object(rerun, "gh_api", return_value=(True, "")), mock.patch(
                "sys.argv", [
                    "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                "--state", str(state_path), "--cause", "infra",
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
                "--state", str(state_path), "--cause", "infra",
                ]
            ):
                rerun.main()
            api.assert_not_called()

    def test_failed_required_jenkins_checks(self):
        failed = rerun.failed_required_jenkins_checks(jenkins_snapshot(), [])
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["name"], "ci-v2/go-sdk")
        self.assertEqual(failed[0]["build_url"], "https://jenkins-milvus-ci.milvus.io/job/team/job/build/27821/")

    def test_split_jenkins_build_url(self):
        split = rerun.split_jenkins_build_url("https://jenkins.example/job/a/job/b/123/")
        self.assertEqual(split[1], 123)
        self.assertTrue(split[0].endswith("/job/a/job/b/"))

    def test_jenkins_rerun_slash_command_mapping(self):
        check = {"name": "ci-v2/go-sdk"}
        command, error = rerun.jenkins_rerun_slash_command(check, {"/ci-rerun-gosdk"})
        self.assertEqual(command, "/ci-rerun-gosdk")
        self.assertIsNone(error)

        command, error = rerun.jenkins_rerun_slash_command(check, {"/ci-rerun-build"})
        self.assertIsNone(command)
        self.assertIn("not advertised", error)

    def test_jenkins_dry_run_and_state_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot_path = Path(directory) / "snapshot.json"
            state_path = Path(directory) / "state.json"
            snapshot_path.write_text(json.dumps(jenkins_snapshot()), encoding="utf-8")
            with mock.patch("sys.argv", [
                "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                "--provider", "jenkins", "--check-name", "ci-v2/go-sdk",
                "--state", str(state_path), "--cause", "infra", "--dry-run",
            ]):
                rerun.main()
            self.assertFalse(state_path.exists())

            notices = [ {"body": "[ci-v2-notice]\n- /ci-rerun-gosdk"} ]
            with mock.patch.object(rerun, "gh_api", return_value=(True, json.dumps(notices))), mock.patch.object(
                rerun, "gh_post_json", return_value=(True, json.dumps({"html_url": "comment-url"}), None)
            ), mock.patch(
                "sys.argv", [
                    "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                    "--provider", "jenkins", "--check-name", "ci-v2/go-sdk",
                    "--state", str(state_path), "--cause", "infra",
                ]
            ):
                rerun.main()
            state = json.loads(state_path.read_text())
            self.assertEqual(state["ciRerunAttempts"][0]["provider"], "jenkins")
            self.assertEqual(state["ciRerunAttempts"][0]["build_number"], 27821)
            self.assertEqual(state["ciRerunAttempts"][0]["method"], "pr-comment")
            self.assertEqual(state["ciRerunAttempts"][0]["slash_command"], "/ci-rerun-gosdk")
            self.assertEqual(state["ciRerunAttempts"][0]["comment_url"], "comment-url")
            self.assertEqual(state["ciRerunAttempts"][0]["cause"], "infra")

            # The same Jenkins build must not be rebuilt again for this head.
            with mock.patch.object(rerun, "gh_api", return_value=(True, json.dumps(notices))), mock.patch.object(
                rerun, "gh_post_json") as post, mock.patch(
                "sys.argv", [
                    "rerun_failed_ci.py", "--snapshot", str(snapshot_path),
                    "--provider", "jenkins", "--check-name", "ci-v2/go-sdk",
                    "--state", str(state_path), "--cause", "infra",
                ]
            ):
                rerun.main()
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
