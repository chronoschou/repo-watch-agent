import json
import os
import unittest
from unittest.mock import patch

import approval
import monitor


class FakeGitHub:
    def __init__(self, pull, reviews=None):
        self.pull = pull
        self.reviews = reviews or []

    def get(self, path):
        return self.pull

    def get_all(self, path):
        return self.reviews


class ApprovalTests(unittest.TestCase):
    def test_parse_payload_rejects_unapproved_repo(self):
        payload = {
            "approvalId": "a" * 32,
            "repo": "attacker/repo",
            "prNumber": 1,
            "headSha": "b" * 40,
            "action": "approve",
        }
        with patch.dict(os.environ, {"APPROVAL_PAYLOAD": json.dumps(payload)}):
            with self.assertRaisesRegex(RuntimeError, "not allowed"):
                approval.parse_payload()

    def test_merge_guard_rejects_changed_head(self):
        github = FakeGitHub(
            {
                "state": "open",
                "mergeable": True,
                "head": {"sha": "c" * 40},
            }
        )
        pull, reason = approval.merge_guard(
            github,
            "chronoschou/Zenisis",
            1,
            "b" * 40,
        )
        self.assertIs(pull, github.pull)
        self.assertIn("head 已變更", reason)

    def test_merge_guard_requires_successful_ci(self):
        github = FakeGitHub(
            {
                "state": "open",
                "mergeable": True,
                "head": {"sha": "b" * 40},
            }
        )
        with patch.object(
            monitor,
            "check_run_summary",
            return_value={"state": "failure", "failed": ["build"]},
        ):
            pull, reason = approval.merge_guard(
                github,
                "chronoschou/Zenisis",
                1,
                "b" * 40,
            )
        self.assertIs(pull, github.pull)
        self.assertIn("CI", reason)


if __name__ == "__main__":
    unittest.main()
