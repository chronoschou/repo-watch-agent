import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
SPEC = importlib.util.spec_from_file_location("line_question_fetch", Path(__file__).resolve().parents[1] / "question.py")
question = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(question)


class FetchPayloadTests(unittest.TestCase):
    def test_id_only_event_is_resolved_from_worker(self):
        stored = {"requestId": "a" * 32, "question": "進度？"}
        env = {"LINE_APPROVAL_URL": "https://w.example/github/notify", "MONITOR_SHARED_SECRET": "s"}
        with patch.dict("os.environ", env), patch.object(
            question.monitor, "post_signed_json", return_value={"ok": True, "question": stored}
        ) as post:
            self.assertEqual(json.loads(question.fetch_payload(json.dumps({"requestId": "a" * 32}))), stored)
        post.assert_called_once_with("https://w.example/github/question", "s", {"requestId": "a" * 32})

    def test_full_payload_passes_through(self):
        raw = json.dumps({"requestId": "a" * 32, "question": "x"})
        self.assertEqual(question.fetch_payload(raw), raw)


if __name__ == "__main__":
    unittest.main()
