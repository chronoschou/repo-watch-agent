import importlib.util
import json
import unittest
from pathlib import Path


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
                }
            )
        )
        self.assertEqual(payload["product"], "fymb")
        self.assertEqual(len(payload["history"]), 1)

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

    def test_normalize_answer_requires_grounded_source_for_answered(self):
        status, answer = question.normalize_answer(
            {
                "status": "answered",
                "answer": "沒有來源的結論",
                "sources": [{"reference": "commit:not-in-packet"}],
            },
            {"commit:" + "a" * 40},
        )
        self.assertEqual(status, "insufficient")
        self.assertNotIn("沒有來源的結論", answer)

    def test_normalize_answer_appends_validated_sources(self):
        sha = "a" * 40
        status, answer = question.normalize_answer(
            {
                "status": "answered",
                "answer": "正式站正常。",
                "sources": [{"reference": f"commit:{sha}"}],
            },
            {f"commit:{sha}"},
        )
        self.assertEqual(status, "answered")
        self.assertIn(f"commit:{sha}", answer)


if __name__ == "__main__":
    unittest.main()
