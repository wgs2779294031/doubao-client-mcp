"""模拟多段云端回复、重启、损坏缓存和批量任务；所有写入均在临时目录。"""
import base64
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_transfer import Fake
from doubao_client_mcp.cdp_client import CancelledError, NeedsChoice
from doubao_client_mcp.cloud_cache import clear_cache
from doubao_client_mcp.cloud_fetch import CloudFetchError
from doubao_client_mcp.cloud_transfer import transfer


class Cloud(Fake):
    data = b"abc" * 2400
    port = 9222
    stop = None
    corrupt = False

    def __init__(self, root):
        super().__init__(root)
        self.calls = []

    def ask_until(self, prompt, check, **kwargs):
        if "wc -c" in prompt:
            self.calls.append("meta")
            if "missing.txt" in prompt:
                check("No such file")
            if "choice.txt" in prompt:
                raise NeedsChoice("choose")
            return super().ask_until(prompt, check, **kwargs)
        start, end = map(int, re.search(r"(\d+),(\d+)p", prompt).groups())
        self.calls.append(start)
        if start == self.stop:
            return dict(ok=False, reason="timeout", text="")
        data = b"x" * len(self.data) if self.corrupt else self.data
        lines = base64.encodebytes(data).decode().splitlines()
        text = "\n".join(lines[start-1:end])
        return dict(ok=check(text), text=text)


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        self.state = self.dest / "state"
        state = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=str(self.state), DOUBAO_CDP_PORT="9222")
        state.start()
        self.addCleanup(state.stop)
        self.db = Cloud(self.dest)

    def get(self, cid="A", path="sample.txt", **kwargs):
        return transfer(self.db, cid, path, self.dest, **kwargs)

    def test_resume_and_repeat(self):
        self.db.stop = 121
        with self.assertRaises(CloudFetchError):
            self.get()
        self.assertEqual(self.db.calls, ["meta", 1, 121])
        self.assertFalse((self.dest / "sample.txt").exists())
        self.db = Cloud(self.dest)
        self.assertEqual(self.get()["cached_chunks"], 1)
        self.assertEqual(self.db.calls, ["meta", 121])
        self.db.calls.clear()
        self.assertEqual(self.get()["cached_chunks"], 2)
        self.assertEqual(self.db.calls, ["meta"])
        self.assertEqual((self.dest / "sample.txt").read_bytes(), self.db.data)

    def test_integrity(self):
        self.get()
        db = sqlite3.connect(str(self.state / "cloud-cache.sqlite3"))
        try:
            with db:
                db.execute("UPDATE chunks SET payload=zeroblob(length(payload)) WHERE part=1")
        finally:
            db.close()
        self.db.calls.clear()
        self.assertEqual(self.get()["cached_chunks"], 1)
        self.assertEqual(self.db.calls, ["meta", 1])
        self.db.data = b"def" * 2400
        self.assertEqual(self.get()["cached_chunks"], 0)
        self.db.corrupt = True
        with self.assertRaises(CloudFetchError) as error:
            self.get(path="broken.md")
        self.assertEqual(error.exception.reason, "sha_mismatch")
        self.assertFalse((self.dest / "broken.md").exists())
        self.db.corrupt = False
        self.assertEqual(self.get(path="broken.md")["cached_chunks"], 0)

    def test_scope_and_cleanup(self):
        self.assertFalse(self.get(cache=False)["cache_enabled"])
        self.assertFalse(self.state.exists())
        self.assertEqual(self.get()["cached_chunks"], 0)
        self.assertEqual(self.get(cid="B")["cached_chunks"], 0)
        self.assertEqual(self.get(path="sub/sample.txt")["cached_chunks"], 0)
        self.db.port = 9333
        self.assertEqual(self.get()["cached_chunks"], 0)
        self.assertEqual(clear_cache(older_than_days=1), 0)
        self.assertEqual(clear_cache(conversation_id="A"), 4)
        self.assertEqual(clear_cache(), 2)
        self.assertEqual(self.get()["cached_chunks"], 2)
        self.assertEqual(clear_cache(port=9333), 2)

    def test_batch(self):
        result = self.get(path="", paths=["a.md", "missing.txt", "b.md", "./a.md"])
        self.assertEqual((result["status"], result["succeeded"]), ("partial", 3))
        self.assertEqual(result["results"][1]["status"], "not_found")
        self.assertTrue(result["results"][3]["duplicate"])
        self.assertEqual(self.db.calls.count("meta"), 3)
        result = self.get(path="", paths=["a.md", "choice.txt", "c.md"],
                          pending=lambda exc, cid: dict(ok=True, status="awaiting_choice", panel_id="p"))
        self.assertEqual(result["panel_id"], "p")
        self.assertEqual(result["results"][-1]["status"], "skipped")
        self.db.stop = 1
        result = self.get(path="", paths=["d.md", "e.md"])
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["results"][-1]["status"], "skipped")

    def test_cancel_and_bounds(self):
        for args in [dict(paths=[]), dict(paths=["a"] * 9), dict(paths=["dir/"]),
                     dict(paths=["x"], path="foo")]:
            args.setdefault("path", "")
            with self.assertRaises(CloudFetchError):
                self.get(**args)
        self.assertEqual(self.db.calls, [])
        with self.assertRaises(CancelledError):
            self.get(path="", paths=["a", "b"], cancel=lambda: 1 in self.db.calls)
        self.assertEqual(self.db.calls, ["meta", 1])
        self.assertFalse((self.dest / "a").exists())

    def test_broken_database(self):
        self.state.mkdir()
        (self.state / "cloud-cache.sqlite3").write_bytes(b"bad database")
        result = self.get()
        self.assertTrue(result["verified"])
        self.assertFalse(result["cache_enabled"])


if __name__ == "__main__":
    unittest.main()
