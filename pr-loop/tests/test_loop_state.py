#!/usr/bin/env python3
import json
import tempfile
import unittest
from pathlib import Path

from helpers import import_script

loop_state = import_script("loop_state", "loop_state.py")


class LoopStateTests(unittest.TestCase):
    def test_protocol_parser(self):
        text = """
ignore
PRLOOP_RUN_ID: r1
  PRLOOP_REPO: owner/repo
PRLOOP_MODE: assisted
PRLOOP_ROUND: 7
PRLOOP_WINDOW_END: 2026-01-01T09:00:00+08:00
PRLOOP_STATUS: pending
"""
        self.assertEqual(loop_state.parse_protocol(text), {
            "run_id": "r1", "repo": "owner/repo", "mode": "assisted",
            "round": "7", "window_end": "2026-01-01T09:00:00+08:00", "status": "pending",
        })

    def test_required_checks_unknown(self):
        self.assertEqual(loop_state.required_checks({"ci": {"required_source": "unknown"}}), {
            "required_names": [], "required_source": "unknown", "required_unknown": True,
            "passed": 0, "failed": 0, "pending": 0, "state": "unknown",
        })

    def test_failed_required_ci_takes_precedence_over_pending(self):
        value = loop_state.required_checks({
            "ci": {"required_source": "mergify", "required_failed": 3, "required_pending": 2}
        })
        self.assertEqual(value["state"], "failed")

    def test_init_update_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            loop_state.init(type("A", (), {
                "state": str(path), "run_id": "r1", "repo": "o/r", "mode": "dry-run",
                "window_start": "s", "window_end": "e", "timezone": "UTC",
            })())
            snapshot = {"repo": "o/r", "number": 1, "head_sha": "a", "pr_author": "me",
                        "threads": [], "ci": {"required_source": "injected", "required_names": ["ci"],
                        "required_passed": 1}}
            snap_path = Path(directory) / "s.json"
            snap_path.write_text(json.dumps(snapshot))
            loop_state.update(type("A", (), {
                "state": str(path), "report": None, "text": "PRLOOP_STATUS: pending",
                "status": None, "snapshot": [str(snap_path)], "fingerprint_changed": True,
                "error": False,
            })())
            state = loop_state.load(path)
            self.assertEqual(state["status"], "pending")
            self.assertEqual(state["latestHeadShaByPr"], {"1": "a"})
            self.assertEqual(len(state["lastSnapshotFingerprints"]), 1)

    def test_update_tracks_no_progress_automatically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            loop_state.init(type("A", (), {
                "state": str(path), "run_id": "r1", "repo": "o/r", "mode": "dry-run",
                "window_start": "s", "window_end": "e", "timezone": "UTC",
            })())

            def snapshot_args(head_sha: str, failed: int):
                snapshot = {
                    "repo": "o/r", "number": 1, "head_sha": head_sha, "pr_author": "me",
                    "threads": [], "ci": {
                        "required_source": "mergify", "required_names": ["ci"],
                        "required_passed": 0, "required_failed": failed,
                    },
                }
                snap_path = Path(directory) / f"{head_sha[:4]}.json"
                snap_path.write_text(json.dumps(snapshot))
                return type("A", (), {
                    "state": str(path), "report": None, "text": "PRLOOP_STATUS: pending",
                    "status": None, "snapshot": [str(snap_path)],
                    "fingerprint_changed": None, "error": False,
                })()

            loop_state.update(snapshot_args("a", 1))
            self.assertEqual(loop_state.load(path)["noProgressRounds"], 0)
            loop_state.update(snapshot_args("a", 1))
            self.assertEqual(loop_state.load(path)["noProgressRounds"], 1)
            loop_state.update(snapshot_args("b", 1))
            self.assertEqual(loop_state.load(path)["noProgressRounds"], 0)


if __name__ == "__main__":
    unittest.main()
