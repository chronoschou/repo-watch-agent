import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "monitor.py"
SPEC = importlib.util.spec_from_file_location("repo_watch_monitor", MODULE_PATH)
monitor = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(monitor)


class MonitorTests(unittest.TestCase):
    def test_check_run_summary_prefers_failure(self):
        class FakeGitHub:
            def get(self, path, accept=None):
                if "check-runs" in path:
                    return {
                        "check_runs": [
                            {"name": "unit", "status": "completed", "conclusion": "success"},
                            {"name": "build", "status": "completed", "conclusion": "failure"},
                        ]
                    }
                return {"state": "success", "statuses": []}

        summary = monitor.check_run_summary(FakeGitHub(), "owner/repo", "abc")
        self.assertEqual(summary["state"], "failure")
        self.assertEqual(summary["failed"], ["build"])

    def test_mergeable_requires_successful_ci(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        pull = {
            "state": "open",
            "mergeable": True,
            "reviewState": "approved",
            "ci": {"state": "pending"},
        }
        result = monitor.enforce_decision_gates(verdict, pull)
        self.assertEqual(result["decision"], "insufficient")

    def test_mergeable_requires_open_pr(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        result = monitor.enforce_decision_gates(verdict, None)
        self.assertEqual(result["decision"], "insufficient")
        self.assertIn("Issue", result["reply"])

    def test_mergeable_requires_no_requested_changes(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        pull = {
            "state": "open",
            "mergeable": True,
            "reviewState": "changes_requested",
            "ci": {"state": "success"},
        }
        result = monitor.enforce_decision_gates(verdict, pull)
        self.assertEqual(result["decision"], "needs_changes")

    def test_state_round_trip_is_whole_file(self):
        state = {"version": 1, "bootstrapAt": None, "repos": {"a/b": {"items": {}}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            monitor.save_state(path, state)
            self.assertEqual(monitor.load_state(path), state)

    def test_mark_item_seen_updates_all_snapshot_ids(self):
        current = {}
        snapshot = {
            "bodyHash": "body",
            "headSha": "head",
            "commentIds": [1, 2],
            "reviewIds": [3],
            "reviewCommentIds": [4],
        }
        monitor.mark_item_seen(current, snapshot, "needs_changes")
        self.assertEqual(current["headSha"], "head")
        self.assertEqual(current["seenCommentIds"], [1, 2])
        self.assertEqual(current["lastDecision"], "needs_changes")

    def test_state_copy_is_independent(self):
        state = {"repos": {"a/b": {"items": {}}}}
        copied = copy.deepcopy(state)
        copied["repos"]["a/b"]["items"]["issue:1"] = {}
        self.assertEqual(state["repos"]["a/b"]["items"], {})


if __name__ == "__main__":
    unittest.main()
