"""Offline tests, with a separate synthetic usage database for each test."""
from concurrent.futures import ThreadPoolExecutor, wait
import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.file = self.state / "usage.sqlite3"
        env = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=str(self.state), DOUBAO_MCP_USAGE="1")
        env.start()
        self.addCleanup(env.stop)

    def test_request_outcomes(self):
        for status in ("done", "running", "awaiting_choice", "blocked", "cancelled", "send_unknown"):
            self.assertTrue(usage.record("doubao_ask", status, 1.25, "豆包 2.1 Pro"))
        self.assertTrue(usage.record("doubao_wait", "done", 3))
        result = usage.report()
        self.assertEqual(result["totals"], dict(requests=7, success=2, running=3, cancelled=1,
                                               failed=1, seconds=10.5, avg_seconds=1.5))
        self.assertEqual([row["requests"] for row in result["by_tool"]], [6, 1])
        self.assertEqual({row["model"]: row["requests"] for row in result["by_model"]},
                         {"": 1, "豆包 2.1 Pro": 6})
        self.assertEqual(len(result["by_day"]), 1)

    def test_window_and_clear(self):
        with patch.object(usage, "_today", return_value=datetime.date(2026, 12, 31)):
            self.assertTrue(usage.record("doubao_ask", "done", 1))
        with patch.object(usage, "_today", return_value=datetime.date(2027, 1, 7)):
            self.assertTrue(usage.record("doubao_ask", "done", 2))
            self.assertEqual(usage.report(7)["totals"]["requests"], 1)
            self.assertEqual(usage.report(8)["totals"]["requests"], 2)
            self.assertFalse(usage.report(clear="false")["ok"])
            self.assertFalse(usage.report(0)["ok"])
            self.assertEqual(usage.report(clear=True)["cleared_requests"], 2)
            self.assertEqual(usage.report(8)["totals"]["requests"], 0)

    def test_disabled(self):
        with patch.dict(os.environ, DOUBAO_MCP_USAGE="0"):
            self.assertFalse(usage.record("doubao_ask", "done", 1))
            self.assertFalse(self.file.exists())
            self.assertFalse(usage.report()["enabled"])
        self.assertFalse(usage.record("doubao_usage", "done", 1))
        self.assertFalse(usage.record("doubao_ask", "done", float("nan")))
        self.assertEqual(usage.report()["totals"]["requests"], 0)

    def test_no_raw_data(self):
        self.assertFalse(usage.record("private/tool", "done", 1))
        for model in ("C:/private/file.md", "123456789" + "12345678", "private\nbody"):
            self.assertTrue(usage.record("doubao_ask", "private response", 1.5, model))
        raw = self.file.read_bytes() + json.dumps(usage.report()).encode()
        self.assertNotIn(b"private", raw)
        self.assertNotIn(b"123456789" + b"12345678", raw)
        self.assertEqual(usage.report()["totals"]["failed"], 3)

    def test_concurrent_aggregate(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: usage.record("doubao_status", "ok", 0.1), range(12)))
        self.assertTrue(all(results))
        self.assertEqual(usage.report()["totals"]["seconds"], 1.2)
        conn = sqlite3.connect(str(self.file))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*), SUM(requests) FROM usage").fetchone(), (1, 12))
        finally:
            conn.close()

    def test_slow_competing_commit_keeps_counter(self):
        self.assertTrue(usage.record("doubao_ask", "done", 1))
        writer = sqlite3.connect(str(self.file))
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        started = threading.Event()

        def record():
            started.set()
            return usage.record("doubao_ask", "done", 1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(record)
            try:
                self.assertTrue(started.wait(5))
                # Slow disks can hold the database beyond the old 3-second limit.
                done, _ = wait([pending], timeout=3.6)
                self.assertFalse(done)
            finally:
                writer.rollback()
            self.assertTrue(pending.result(timeout=10))
        self.assertEqual(usage.report()["totals"]["requests"], 2)

    def test_fault(self):
        self.file.write_bytes(b"not-a-database")
        self.assertFalse(usage.record("doubao_ask", "done", 1))
        self.assertEqual(usage.report()["status"], "usage_unavailable")
        self.assertFalse(usage.report(clear=True)["ok"])


if __name__ == "__main__":
    unittest.main()
