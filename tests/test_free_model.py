import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor

ENV = {"LINE_APPROVAL_URL": "https://w.example/github/notify", "MONITOR_SHARED_SECRET": "s"}


class FreeModelTests(unittest.TestCase):
    def test_free_model_is_used_first(self):
        with patch.dict("os.environ", ENV), patch.object(monitor, "post_signed_json", return_value={"content": "{}"}), patch.object(monitor, "urlopen") as paid:
            self.assertEqual(monitor.request_deepseek("key", "m", [])[1], "{}")
        paid.assert_not_called()

    def test_deepseek_stays_off_unless_enabled(self):
        with patch.dict("os.environ", ENV), patch.object(monitor, "post_signed_json", side_effect=RuntimeError("503")), patch.object(monitor, "urlopen") as paid:
            with self.assertRaises(monitor.ModelUnavailable):
                monitor.request_deepseek("key", "m", [])
        paid.assert_not_called()


if __name__ == "__main__":
    unittest.main()
