import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "question.py"
SPEC = importlib.util.spec_from_file_location("line_question", MODULE_PATH)
question = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(question)


class QuestionTests(unittest.TestCase):
    def test_parse_payload_validates_request_and_history(self):
        payload = question.parse_payload(
            json.dumps(
                {
                    "requestId": "a" * 32,
                    "question": "FYM 現在跑哪一版？",
                    "product": "fymb",
                    "history": [{"role": "user", "text": "前一題", "at": "now"}],
                    "agentState": {
                        "product": "fymb",
                        "focus": {
                            "kind": "pull_request",
                            "reference": "pull_request:#32",
                            "title": "修正錯誤分類",
                        },
                    },
                }
            )
        )
        self.assertEqual(payload["product"], "fymb")
        self.assertEqual(len(payload["history"]), 1)
        self.assertEqual(payload["agentState"]["focus"]["reference"], "pull_request:#32")

    def test_select_product_supports_explicit_and_alias_questions(self):
        self.assertEqual(question.select_product("anything", "zenisis"), "zenisis")
        self.assertEqual(question.select_product("MARGOD 最近改了什麼？", "auto"), "margod")
        self.assertEqual(question.select_product("Genevis 現在版本？", "auto"), "zenisis")
        self.assertIsNone(question.select_product("現在版本？", "auto"))

    def test_code_terms_extracts_identifiers_without_duplicates(self):
        self.assertEqual(
            question.code_terms("check monitor.py and monitor.py and Cloudflare"),
            ["monitor.py", "Cloudflare"],
        )

    def test_codegraph_is_only_requested_for_code_structure_questions(self):
        self.assertFalse(question.needs_code_context("現在進度？"))
        self.assertFalse(question.needs_code_context("正式站是哪個版本？"))
        self.assertTrue(question.needs_code_context("這個錯誤是哪個函式造成的？"))
        self.assertTrue(question.needs_code_context("safeFetch 在哪裡？"))

    def test_status_questions_are_eligible_for_grounded_progress(self):
        self.assertTrue(question.is_status_question("進度？"))
        self.assertTrue(question.is_status_question("現在 production 是哪一版？"))
        self.assertTrue(question.is_status_question("最近有什麼新 PR？"))
        self.assertFalse(question.is_status_question("這個函式在哪裡？"))

    def test_normalize_answer_requires_grounded_source_for_answered(self):
        status, answer, next_step, waiting_on = question.normalize_answer(
            {
                "status": "answered",
                "answer": "沒有來源的結論",
                "sources": [{"reference": "commit:not-in-packet"}],
            },
            {"commit:" + "a" * 40},
        )
        self.assertEqual(status, "insufficient")
        self.assertNotIn("沒有來源的結論", answer)
        self.assertEqual(next_step, "")
        self.assertEqual(waiting_on, "")

    def test_normalize_answer_appends_validated_sources(self):
        sha = "a" * 40
        status, answer, next_step, waiting_on = question.normalize_answer(
            {
                "status": "answered",
                "answer": "正式站正常。",
                "nextStep": "繼續觀察下一個部署",
                "waitingOn": "CI 完成",
                "sources": [{"reference": f"commit:{sha}"}],
            },
            {f"commit:{sha}"},
        )
        self.assertEqual(status, "answered")
        self.assertIn(f"commit:{sha}", answer)
        self.assertEqual(next_step, "繼續觀察下一個部署")
        self.assertEqual(waiting_on, "CI 完成")

    def test_normalize_answer_canonicalizes_common_model_references(self):
        sha = "a" * 40
        allowed = {f"commit:{sha}", "pull_request:#45"}
        status, answer, _, _ = question.normalize_answer(
            {
                "status": "answered",
                "answer": "PR #45 已完成。",
                "sources": [
                    {"reference": "https://github.com/chronosou/fymb/pull/45"},
                    {"reference": sha[:12]},
                ],
            },
            allowed,
        )
        self.assertEqual(status, "answered")
        self.assertIn("pull_request:#45", answer)
        self.assertIn(f"commit:{sha}", answer)

    def test_grounded_status_answer_never_degrades_to_generic_insufficient(self):
        sha = "a" * 40
        packet = {
            "product": "FYM",
            "health": {"ok": True, "commitSha": sha},
            "recentCommits": [{"sha": sha}],
            "recentItems": [
                {
                    "kind": "pull_request",
                    "number": 45,
                    "state": "open",
                    "title": "修正 clip fetch",
                }
            ],
            "changesSinceLastCheck": {"firstCheck": False, "changes": []},
            "latestWorkflows": [],
            "sourceReferences": [
                "health:https://example.test/health",
                f"commit:{sha}",
                "pull_request:#45",
            ],
        }
        status, answer, next_step, waiting_on = question.grounded_status_answer(packet)
        self.assertEqual(status, "answered")
        self.assertIn("main 與 production 都是 aaaaaaaaaaaa", answer)
        self.assertIn("沒有新變更", answer)
        self.assertIn("PR #45", answer)
        self.assertIn("health:https://example.test/health", answer)
        self.assertEqual(next_step, "")
        self.assertEqual(waiting_on, "")

    def test_grounded_status_answer_reports_no_open_items_explicitly(self):
        sha = "b" * 40
        packet = {
            "product": "FYM",
            "question": "現在版本與 open PR/Issue 是什麼？",
            "health": {"ok": True, "commitSha": sha},
            "recentCommits": [{"sha": sha, "message": "latest change"}],
            "recentItems": [],
            "changesSinceLastCheck": {"firstCheck": False, "changes": []},
            "latestWorkflows": [],
            "sourceReferences": [
                "health:https://example.test/health",
                f"commit:{sha}",
            ],
        }
        status, answer, _, _ = question.grounded_status_answer(packet)
        self.assertEqual(status, "answered")
        self.assertIn("目前 Open PR：0；Open Issue：0", answer)

    def test_answer_question_uses_packet_for_status_without_deepseek(self):
        sha = "c" * 40
        packet = {
            "product": "FYM",
            "question": "現在版本是什麼？",
            "health": {"ok": True, "commitSha": sha},
            "recentCommits": [{"sha": sha, "message": "latest change"}],
            "recentItems": [],
            "changesSinceLastCheck": {"firstCheck": False, "changes": []},
            "latestWorkflows": [],
            "sourceReferences": [
                "health:https://example.test/health",
                f"commit:{sha}",
            ],
        }
        payload = {
            "requestId": "d" * 32,
            "question": "現在版本是什麼？",
            "product": "fymb",
            "history": [],
            "agentState": {},
        }
        repos = [
            {
                "name": "chronoschou/fymb",
                "product": "FYM",
                "default_branch": "main",
                "health_url": "https://example.test/health",
                "health_mode": "http",
            }
        ]
        with (
            patch.object(question.monitor, "load_config", return_value=(None, repos)),
            patch.object(question, "build_packet", return_value=(packet, set(packet["sourceReferences"]))),
            patch.object(
                question.monitor,
                "request_deepseek",
                side_effect=AssertionError("status questions must not call DeepSeek"),
            ),
        ):
            status, answer, _ = question.answer_question(payload, object())
        self.assertEqual(status, "answered")
        self.assertIn(f"commit:{sha}", answer)

    def test_target_uses_explicit_number_then_previous_focus(self):
        state = {
            "product": "zenisis",
            "focus": {
                "kind": "pull_request",
                "reference": "pull_request:#38",
                "title": "QA fixes",
            },
        }
        self.assertEqual(
            question.selected_target_number("Zenisis PR 55 進度？", state, "zenisis"),
            55,
        )
        self.assertEqual(
            question.selected_target_number("現在進度？", state, "zenisis"),
            38,
        )
        self.assertIsNone(
            question.selected_target_number("現在進度？", state, "fymb"),
        )
        self.assertIsNone(
            question.selected_target_number("最近改了什麼？", state, "zenisis"),
        )

    def test_changes_since_last_check_reports_only_real_changes(self):
        previous = {
            "snapshot": {
                "headSha": "a" * 40,
                "healthCommitSha": "b" * 40,
                "items": [
                    {
                        "kind": "pull_request",
                        "number": 38,
                        "state": "open",
                        "updatedAt": "2026-12-08T10:00:00Z",
                    }
                ],
            }
        }
        current = {
            "headSha": "c" * 40,
            "healthCommitSha": "b" * 40,
            "items": [
                {
                    "kind": "pull_request",
                    "number": 38,
                    "state": "closed",
                    "updatedAt": "2026-12-08T11:00:00Z",
                }
            ],
        }
        delta = question.changes_since_last_check(previous, current)
        self.assertFalse(delta["firstCheck"])
        self.assertTrue(any("HEAD changed" in item for item in delta["changes"]))
        self.assertTrue(any("#38 changed" in item for item in delta["changes"]))

    def test_next_agent_state_keeps_active_pr_focus(self):
        state = question.next_agent_state(
            "zenisis",
            "進度？",
            "PR #38 已合併。",
            "觀察正式部署",
            "",
            {},
            {
                "targetedItem": {
                    "kind": "pull_request",
                    "number": 38,
                    "title": "QA fixes",
                    "headSha": "a" * 40,
                },
                "health": {"ok": True, "commitSha": "b" * 40},
                "recentCommits": [],
                "recentItems": [],
            },
        )
        self.assertEqual(state["focus"]["reference"], "pull_request:#38")
        self.assertEqual(state["nextStep"], "觀察正式部署")


if __name__ == "__main__":
    unittest.main()
