"""Offline regression tests for cloud downloads and local artifact attribution."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from doubao_client_mcp.artifacts import collect_local
from doubao_client_mcp.cloud_fetch import (
    CloudFetchError, LIST_END, list_prompt, local_save_path, save_unique,
)
from doubao_client_mcp.cloud_transfer import transfer


class Fake:
    _ART_JS = "panel"
    _ART_EXT = (".md", ".csv")
    page = "A"
    data = b""
    panel = ()

    def __init__(self, root):
        self.root = root
        self.turn_context = {"conversation_id": "A", "baseline": {}}

    def _chats_root(self):
        return str(self.root)

    def ev(self, expr, **kwargs):
        return json.dumps([str(p) for p in self.panel])

    def open_conversation(self, cid):
        self.page = cid

    def current_conversation(self):
        return {"conversation_id": self.page}

    def current_env(self):
        return "云电脑"

    def task_state(self):
        return {}

    def ask_until(self, prompt, check, **kwargs):
        if "wc -c" in prompt:
            text = "%d /file\n%s /file" % (len(self.data), hashlib.sha256(self.data).hexdigest())
        else:
            text = base64.b64encode(self.data).decode()
        return dict(ok=check(text), text=text)


class TransferTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        state = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=str(self.dest / "state"))
        state.start()
        self.addCleanup(state.stop)
        self.db = Fake(self.dest)

    def test_versions(self):
        self.db.data = b"first"
        first = transfer(self.db, "A", "draft/file.md", self.dest)
        self.db.data = b"second"
        second = transfer(self.db, "A", "final/file.md", self.dest)
        self.assertEqual(Path(first["local_path"]).read_bytes(), b"first")
        self.assertEqual(Path(second["local_path"]).read_bytes(), b"second")

    def test_empty(self):
        result = transfer(self.db, "A", "empty.md", self.dest)
        self.assertEqual(Path(result["local_path"]).read_bytes(), b"")
        self.assertEqual(result["chunks"], 0)
        self.db.ask_until = lambda *a, **k: dict(ok=True, text="0 /file\n" + "a"*64)
        with self.assertRaises(CloudFetchError) as exc:
            transfer(self.db, "A", "bad.md", self.dest)
        self.assertEqual(exc.exception.reason, "sha_mismatch")
        self.assertFalse((self.dest / "bad.md").exists())

    def test_atomic(self):
        target = str(self.dest / "file.md")
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda n: save_unique(target, bytes([n])), range(10)))
        self.assertEqual([Path(p).read_bytes()[0] for p in paths], list(range(10)))
        with patch("os.fsync", side_effect=OSError):
            with self.assertRaises(OSError):
                save_unique(target, b"more")
        self.assertEqual(len(list(self.dest.iterdir())), 10)
        self.assertEqual(Path(local_save_path("A", "/x/NUL.md", self.dest)).name, "_NUL.md")

    def test_listing(self):
        self.assertIn("&& echo " + LIST_END, list_prompt("/tmp/test"))
        self.assertTrue(LIST_END[0].isalnum() and LIST_END[-1].isalnum())
        self.db.ask_until = lambda *a, **k: dict(ok=False, reason="timeout", text="")
        with self.assertRaises(CloudFetchError) as exc:
            transfer(self.db, "A")
        self.assertEqual(exc.exception.reason, "timeout")
        for text, status, count in [("", "list_incomplete", 0), ("3 /f", "list_incomplete", 1),
                                    (LIST_END, "done", 0), ("3 /f\n"+LIST_END, "done", 1)]:
            self.db.ask_until = lambda *a, **k: dict(ok=True, text=text)
            result = transfer(self.db, "A")
            self.assertEqual((result["status"], result["count"]), (status, count))

    def test_switched(self):
        def switched(*a, **kw):
            self.db.page = "B"
            return dict(ok=True, text=LIST_END)
        self.db.ask_until = switched
        with self.assertRaises(CloudFetchError) as exc:
            transfer(self.db, "A")
        self.assertEqual(exc.exception.reason, "conversation_changed")

    def test_artifacts(self):
        self.db.root = self.dest / "2026-12-30"
        day1 = self.dest / "2026-12-29"
        for folder in [day1 / "A", day1 / "B", self.db.root / "A"]:
            folder.mkdir(parents=True)
        old, new, other = day1 / "A/old.md", day1 / "A/new.mp4", day1 / "B/B.csv"
        audio = self.db.root / "A/song.wav"
        start = time.mktime((2026, 12, 29, 22, 0, 0, 0, 0, -1))
        for path in [old, new, other, audio]:
            path.write_bytes(b"data")
            os.utime(path, (start + 60, start + 60))
        self.db.turn_context.update(started_at=start,
                                    baseline={os.path.normcase(str(old)): old.stat().st_mtime})
        self.db.panel = [old, audio]
        files = collect_local(self.db, since_ts=start+1000)
        self.assertEqual([f["name"] for f in files], ["song.wav", "new.mp4"])
        self.assertEqual([f["name"] for f in self.db.artifact_candidates], ["B.csv"])
        self.db.panel = []
        self.assertEqual({f["name"] for f in collect_local(self.db)}, {"song.wav", "new.mp4"})
        self.db.page = "B"
        self.assertEqual(collect_local(self.db), [])
        self.assertEqual(self.db.artifact_candidates, [])


if __name__ == "__main__":
    unittest.main()
