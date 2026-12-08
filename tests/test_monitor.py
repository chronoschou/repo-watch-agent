import copy
import importlib.util
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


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
                if path.endswith("/status"):
                    return {"state": "success", "statuses": []}
                return {"workflow_runs": []}

        summary = monitor.check_run_summary(FakeGitHub(), "owner/repo", "abc")
        self.assertEqual(summary["state"], "failure")
        self.assertEqual(summary["failed"], ["build"])

    def test_check_run_summary_falls_back_to_actions(self):
        class FakeGitHub:
            def get(self, path, accept=None):
                if "check-runs" in path:
                    raise RuntimeError("GitHub API 403: forbidden")
                if path.endswith("/status"):
                    return {"state": "pending", "statuses": []}
                return {
                    "workflow_runs": [
                        {
                            "name": "CI",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                }

        summary = monitor.check_run_summary(FakeGitHub(), "owner/repo", "abc")
        self.assertEqual(summary["state"], "success")
        self.assertEqual(summary["success"], ["CI"])
        self.assertFalse(summary["checkRunAccess"])

    def test_check_run_summary_ignores_retired_deployments(self):
        class FakeGitHub:
            def get(self, path, accept=None):
                if "check-runs" in path:
                    return {"check_runs": []}
                if path.endswith("/status"):
                    return {
                        "state": "failure",
                        "statuses": [
                            {
                                "context": "Vercel",
                                "state": "failure",
                                "description": "Deployment was blocked",
                            }
                        ],
                    }
                return {
                    "workflow_runs": [
                        {
                            "name": "CI",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ]
                }

        summary = monitor.check_run_summary(FakeGitHub(), "owner/repo", "abc")
        self.assertEqual(summary["state"], "success")
        self.assertEqual(summary["ignored"], ["Vercel"])

    def test_build_diff_marks_truncation(self):
        files = [
            {
                "filename": f"{name}.ts",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": name * 12_000,
            }
            for name in ("a", "b", "c", "d")
        ]
        diff, paths, truncated = monitor.build_diff(files)
        self.assertTrue(truncated)
        self.assertIn("其餘變更已省略", diff)
        self.assertEqual(paths, ["a.ts", "b.ts", "c.ts", "d.ts"])

    def test_truncated_pr_suppresses_public_evidence_request(self):
        verdict = {
            "decision": "insufficient",
            "internalReviewIncomplete": False,
            "requestedEvidence": ["請提供完整 diff"],
        }
        should_post, _ = monitor.should_post_insufficient_reply(
            verdict,
            {"reviewCoverage": {"diffTruncated": True}},
            {},
        )
        self.assertFalse(should_post)

    def test_duplicate_insufficient_request_is_suppressed(self):
        verdict = {
            "decision": "insufficient",
            "internalReviewIncomplete": False,
            "requestedEvidence": ["CI log"],
        }
        first, request_hash = monitor.should_post_insufficient_reply(
            verdict,
            {"reviewCoverage": {"diffTruncated": False}},
            {},
        )
        second, _ = monitor.should_post_insufficient_reply(
            verdict,
            {"reviewCoverage": {"diffTruncated": False}},
            {
                "lastDecision": "insufficient",
                "lastEvidenceRequestHash": request_hash,
            },
        )
        self.assertTrue(first)
        self.assertFalse(second)

    def test_duplicate_needs_changes_request_is_suppressed(self):
        verdict = {
            "decision": "needs_changes",
            "verification": ["pnpm run doc-sync", "更新同一支 PR 的 HEAD"],
        }
        pull = {"headSha": "a" * 40}
        first, request_hash = monitor.should_post_needs_changes_reply(
            verdict,
            pull,
            {},
        )
        second, _ = monitor.should_post_needs_changes_reply(
            verdict,
            pull,
            {
                "lastDecision": "needs_changes",
                "lastNeedsChangesHash": request_hash,
            },
        )
        self.assertTrue(first)
        self.assertFalse(second)

    def test_needs_changes_reply_is_allowed_for_a_new_head(self):
        verdict = {
            "decision": "needs_changes",
            "verification": ["pnpm run doc-sync"],
        }
        _, old_hash = monitor.should_post_needs_changes_reply(
            verdict,
            {"headSha": "a" * 40},
            {},
        )
        should_post, _ = monitor.should_post_needs_changes_reply(
            verdict,
            {"headSha": "b" * 40},
            {
                "lastDecision": "needs_changes",
                "lastNeedsChangesHash": old_hash,
            },
        )
        self.assertTrue(should_post)

    def test_legacy_needs_changes_reply_on_same_head_is_suppressed(self):
        verdict = {
            "decision": "needs_changes",
            "verification": ["pnpm run doc-sync"],
        }
        pull = {"headSha": "a" * 40}
        should_post, request_hash = monitor.should_post_needs_changes_reply(
            verdict,
            pull,
            {
                "lastDecision": "needs_changes",
                "headSha": "a" * 40,
                "lastReplyUrl": "https://github.com/example/pr/15#issuecomment-1",
            },
        )
        self.assertFalse(should_post)
        self.assertTrue(request_hash)

    def test_mergeable_requires_successful_ci(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        pull = {
            "state": "open",
            "mergeable": True,
            "reviewState": "approved",
            "ci": {"state": "pending"},
        }
        result = monitor.enforce_decision_gates(
            verdict,
            pull,
            {"pullRequest": pull, "conversation": []},
            {"references": []},
        )
        self.assertEqual(result["decision"], "insufficient")

    def test_mergeable_requires_open_pr(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        result = monitor.enforce_decision_gates(
            verdict,
            None,
            {"pullRequest": None, "conversation": []},
            {"references": []},
        )
        self.assertEqual(result["decision"], "insufficient")
        self.assertIn("資料不足", result["reply"])

    def test_mergeable_requires_no_requested_changes(self):
        verdict = {"decision": "mergeable", "reply": "可以"}
        pull = {
            "state": "open",
            "mergeable": True,
            "reviewState": "changes_requested",
            "ci": {"state": "success"},
        }
        result = monitor.enforce_decision_gates(
            verdict,
            pull,
            {"pullRequest": pull, "conversation": []},
            {"references": []},
        )
        self.assertEqual(result["decision"], "needs_changes")

    def test_ungrounded_code_claim_is_downgraded(self):
        verdict = {
            "decision": "needs_changes",
            "reply": "沒有提供證據的根因",
            "evidence": [
                {
                    "kind": "code",
                    "path": "does/not/exist.ts",
                    "line": 99,
                    "quote": "invented()",
                    "fact": "捏造的根因",
                }
            ],
            "verification": [],
            "requestedEvidence": [],
        }
        result = monitor.enforce_decision_gates(
            verdict,
            None,
            {"pullRequest": None, "conversation": []},
            {"references": []},
        )
        self.assertEqual(result["decision"], "insufficient")
        self.assertNotIn("捏造的根因", result["reply"])

    def test_grounded_code_evidence_is_accepted(self):
        source = "export function run() {\n  return broken();\n}"
        pull = {
            "state": "open",
            "mergeable": True,
            "reviewState": "approved",
            "ci": {"state": "success", "failed": [], "success": ["CI"]},
            "changedFiles": ["lib/run.ts"],
            "diff": "+  return broken();",
        }
        verdict = {
            "decision": "needs_changes",
            "reply": "草稿",
            "evidence": [
                {
                    "kind": "code",
                    "path": "lib/run.ts",
                    "line": 2,
                    "quote": "return broken();",
                    "fact": "函式直接回傳未處理的 broken 結果。",
                }
            ],
            "verification": ["補上失敗案例測試"],
            "requestedEvidence": [],
        }
        result = monitor.enforce_decision_gates(
            verdict,
            pull,
            {"pullRequest": pull, "conversation": []},
            {
                "references": [
                    {
                        "path": "lib/run.ts",
                        "startLine": 1,
                        "endLine": 3,
                        "content": source,
                    }
                ]
            },
        )
        self.assertEqual(result["decision"], "needs_changes")
        self.assertIn("`lib/run.ts:2`", result["reply"])

    def test_state_round_trip_is_whole_file(self):
        state = {"version": 1, "bootstrapAt": None, "repos": {"a/b": {"items": {}}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            monitor.save_state(path, state)
            self.assertEqual(monitor.load_state(path), state)

    def test_parse_json_object_accepts_fenced_json_with_preamble(self):
        content = (
            "以下是審查結果：\n"
            "```json\n"
            '{"decision":"insufficient","reply":"需要證據","evidence":[]}\n'
            "```\n"
            "以上。"
        )
        parsed = monitor.parse_json_object(content)
        self.assertEqual(parsed["decision"], "insufficient")

    def test_parse_json_object_extracts_balanced_json_from_prose(self):
        content = (
            '結果為 {"decision":"needs_changes","reply":"修正 {parser}",'
            '"evidence":[{"quote":"a \\"quoted\\" value"}]} 請參考。'
        )
        parsed = monitor.parse_json_object(content)
        self.assertEqual(parsed["decision"], "needs_changes")
        self.assertEqual(parsed["evidence"][0]["quote"], 'a "quoted" value')

    def test_parse_json_object_rejects_truncated_json(self):
        with self.assertRaises(ValueError):
            monitor.parse_json_object('{"decision":"insufficient","reply":"未完')

    def test_schedule_keepalive_updates_monthly_only_for_scheduled_runs(self):
        current = datetime(2026, 12, 2, tzinfo=timezone.utc)
        state = {}
        self.assertFalse(
            monitor.refresh_schedule_keepalive(state, current, event_name="push")
        )
        self.assertTrue(
            monitor.refresh_schedule_keepalive(state, current, event_name="schedule")
        )
        self.assertEqual(state["lastScheduledHeartbeatAt"], "2026-12-02T00:00:00Z")
        self.assertFalse(
            monitor.refresh_schedule_keepalive(
                state,
                current + timedelta(days=29),
                event_name="schedule",
            )
        )
        self.assertTrue(
            monitor.refresh_schedule_keepalive(
                state,
                current + timedelta(days=30),
                event_name="schedule",
            )
        )
        self.assertEqual(state["lastScheduledHeartbeatAt"], "2027-01-01T00:00:00Z")

    def test_parse_health_release_supports_nested_release_fields(self):
        parsed = monitor.parse_health_release(
            {
                "ok": True,
                "release": {
                    "deployment": "cloudflare-workers",
                    "commitSha": "58194b8d4bff",
                },
            }
        )
        self.assertEqual(parsed["deployment"], "cloudflare-workers")
        self.assertEqual(parsed["commitSha"], "58194b8d4bff")

    def test_call_deepseek_repairs_invalid_json_without_resending_repo(self):
        initial = (
            {"usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
            '{"decision":"insufficient","reply":"需要證據","evidence":[',
        )
        repaired = (
            {"usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}},
            '{"decision":"insufficient","reply":"需要證據","evidence":[]}',
        )
        with patch.object(
            monitor,
            "request_deepseek",
            side_effect=[initial, repaired],
        ) as request:
            verdict = monitor.call_deepseek("key", "deepseek-chat", {"smokeTest": True})
        self.assertEqual(verdict["decision"], "insufficient")
        self.assertEqual(verdict["usage"]["total_tokens"], 160)
        self.assertEqual(request.call_count, 2)
        repair_messages = request.call_args_list[1].args[2]
        self.assertNotIn("smokeTest", repair_messages[1]["content"])

    def test_call_deepseek_retries_invalid_schema_with_full_context(self):
        initial = (
            {"usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
            '{"decision":"","reply":"需要重試","evidence":[]}',
        )
        retried = (
            {"usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}},
            '{"decision":"insufficient","reply":"需要證據","evidence":[]}',
        )
        with patch.object(
            monitor,
            "request_deepseek",
            side_effect=[initial, retried],
        ) as request:
            verdict = monitor.call_deepseek(
                "key",
                "deepseek-chat",
                {"smokeTest": True, "instruction": "review"},
            )
        self.assertEqual(verdict["decision"], "insufficient")
        self.assertEqual(verdict["usage"]["total_tokens"], 270)
        self.assertEqual(request.call_count, 2)
        retry_messages = request.call_args_list[1].args[2]
        self.assertIn("smokeTest", retry_messages[1]["content"])
        self.assertIn("不符合必要 JSON schema", retry_messages[-1]["content"])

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

    def test_forced_work_marks_manual_recheck(self):
        class FakeGitHub:
            def get(self, path):
                if path.endswith("/issues/4"):
                    return {
                        "number": 4,
                        "title": "Fix",
                        "body": "Body",
                        "state": "open",
                        "user": {"login": "awdvgyj0013-ui"},
                        "html_url": "https://example.test/pr/4",
                        "updated_at": "2026-12-01T00:00:00Z",
                        "pull_request": {},
                    }
                return {
                    "number": 4,
                    "title": "Fix",
                    "body": "Body",
                    "html_url": "https://example.test/pr/4",
                    "head": {"sha": "a" * 40},
                }

            def get_all(self, path):
                return []

        section = {"items": {}}
        work = monitor.forced_work(FakeGitHub(), "owner/repo", 4, section)
        self.assertTrue(work["pending"]["manualRecheck"])
        self.assertTrue(work["pending"]["head"])


if __name__ == "__main__":
    unittest.main()
