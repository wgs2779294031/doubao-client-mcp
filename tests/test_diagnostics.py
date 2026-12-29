"""Only fixed fields may leave the untrusted status and environment."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import diagnostics, __version__


class Diagnostics(unittest.TestCase):
    def test_private_values(self):
        private = "private-session"
        status = {
            "pid": 423494, "server_version": private, "title": private, "user": private,
            "error": private, "warnings": [private], "page_url": "https://example.invalid/" + private,
            "logged_in": private, "cdp_alive": True, "usable": 1, "port": 9333,
            "health": {"dialog": {"text": private}, "error": private,
                       "selectors": {private: 42, "input_box": 0, "contenteditable": True,
                                     "model_chip": 10**18, "message_text": private},
                       "missing_required": ["input_box", private, "message_text"],
                       "options_panel": private},
        }
        with patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=private, DOUBAO_ISOLATED="1",
                        DOUBAO_MCP_SCREENSHOTS="yes", DOUBAO_MCP_USAGE="off"), \
                patch.object(Path, "open", side_effect=AssertionError("default write")):
            result = diagnostics.report(status)
        self.assertTrue(result["ok"])
        self.assertFalse(result["saved"])
        payload = result["report"]
        self.assertNotIn(private, json.dumps(result))
        self.assertEqual(payload["server_version"], __version__)
        self.assertTrue(payload["environment"]["isolated"])
        self.assertTrue(payload["environment"]["screenshots_enabled"])
        self.assertFalse(payload["environment"]["usage_enabled"])
        self.assertIsNone(payload["status"]["logged_in"])
        self.assertIsNone(payload["status"]["usable"])
        self.assertNotIn("pid", payload["status"])
        self.assertNotIn("port", payload["status"])
        self.assertEqual(payload["health"]["selectors"], {"input_box": 0})
        self.assertTrue(payload["health"]["dialog_visible"])
        self.assertEqual(payload["health"]["missing_required"], ["input_box"])

    def test_missing_status(self):
        for status in (None, {}, {"health": "bad"}, {"health": {"selectors": [], "missing_required": 1}}):
            summary = diagnostics.report(status)["report"]
            self.assertIsNone(summary["status"]["cdp_alive"])
            self.assertEqual(summary["health"]["selectors"], {})

    def test_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "私人路径.json"
            result = diagnostics.report({"usable": True}, str(path))
            self.assertTrue(result["saved"])
            self.assertNotIn(str(path.name), str(result))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), result["report"])
            old = path.read_bytes()
            second = diagnostics.report({}, str(path))
            self.assertEqual(second["error"], "destination_exists")
            self.assertNotIn(str(path.name), str(second))
            self.assertEqual(path.read_bytes(), old)
            invalid = diagnostics.report({}, str(path.with_suffix(".txt")))
            self.assertEqual(invalid["error"], "invalid_destination")
            failure = diagnostics.report({}, str(path / "private.json"))
            self.assertEqual(failure["error"], "save_failed")
            self.assertNotIn("private.json", str(failure))

    def test_invalid_destination(self):
        for value in ("relative.json", None):
            self.assertEqual(diagnostics.report({}, value)["error"], "invalid_destination")


if __name__ == "__main__":
    unittest.main()
