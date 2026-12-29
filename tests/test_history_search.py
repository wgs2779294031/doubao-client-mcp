"""Foreground history regressions with a simulated client and temporary export files."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import history_search as hs


class Fake:
    current = "orig"
    blocked = ""
    override = None
    complete = True
    changed = None
    stale = False

    def __init__(self):
        self.opened = []
        self.scans = []
        self.messages = [
            {"message_id": "m1", "role": "user", "text": "找 a.B"},
            {"message_id": "m2", "role": "assistant", "text": "A.b\n    代码\n```"},
        ]

    def current_conversation(self):
        return {"conversation_id": self.current}

    def list_conversations(self, limit):
        return [{"conversation_id": cid} for cid in ["orig", "test", "next"][:limit]]

    def ev(self, script, timeout, read_only):
        expected, target = json.loads(script.split(")(")[-1][:-1])
        assert read_only == (not target)
        if expected != self.current or self.blocked:
            return dict(cid=self.current, blocked=self.blocked or "会话已切换")
        state = dict(cid=self.current, ids=["orig" if self.stale else self.current])
        if target:
            self.opened.append(target)
            self.current = target
        return state

    def history(self, limit, max_chars, checkpoint):
        assert limit == max_chars == 0
        checkpoint()
        self.scans.append(self.current)
        if self.changed:
            self.changed()
        checkpoint()
        return dict(conversation_id=self.override or self.current, complete=self.complete,
                    title="测试", messages=self.messages)


class History(unittest.TestCase):
    def setUp(self):
        self.db = Fake()
        fast = patch.object(hs.time, "sleep")
        fast.start()
        self.addCleanup(fast.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "会话.json"

    def test_search(self):
        r = hs.search(self.db, "a.b", ["test", "test", "next"])
        self.assertEqual(r["scanned"], ["test", "next"])
        self.assertEqual([m["message_id"] for m in r["matches"]], ["m1", "m2"] * 2)
        self.assertTrue(r["ok"] and r["restored"])
        self.assertFalse(r["partial"])
        self.assertEqual(self.db.opened, ["test", "next", "orig"])

    def test_visible_scope_and_limits(self):
        r = hs.search(self.db, ".", max_conversations=2, limit=1)
        self.assertEqual(r["scope"], "visible_sidebar")
        self.assertTrue(r["partial"])
        self.assertEqual(r["count"], 1)
        self.assertEqual([i["reason"] for i in r["issues"]], ["max_conversations", "limit"])
        self.assertEqual(self.db.scans, ["orig"])
        self.assertEqual(r["unscanned"], ["test", "next"])

    def test_explicit_empty_ids_never_expand_scope(self):
        with self.assertRaises(ValueError):
            hs.search(self.db, "x", [])
        self.assertEqual(self.db.opened, [])

    def test_interruption(self):
        self.db.changed = lambda: setattr(self.db, "current", "user")
        r = hs.search(self.db, ".", ["test", "next"])
        self.assertTrue(r["partial"])
        self.assertEqual(r["matches"], [])
        self.assertFalse(r["restored"])
        self.assertEqual(self.db.opened, ["test"])
        self.assertEqual(self.db.current, "user")

    def test_blocked(self):
        for reason in ("正在生成", "正在交互", "有未发送的草稿或附件"):
            self.db.blocked = reason
            r = hs.search(self.db, ".", ["test"])
            self.assertIn(reason, str(r["issues"]))
            self.assertFalse(self.db.opened)
            self.assertFalse(self.db.scans)

    def test_draft_before_restore(self):
        self.db.changed = lambda: setattr(self.db, "blocked", "草稿")
        r = hs.export_history(self.db, "test", self.path)
        self.assertFalse(r["ok"] or r["restored"] or self.path.exists())
        self.assertEqual(self.db.opened, ["test"])

    def test_cancel(self):
        with self.assertRaises(hs.CancelledError):
            hs.search(self.db, ".", ["test"], cancel=lambda: bool(self.db.scans))
        self.assertEqual(self.db.opened, ["test", "orig"])

    def test_wrong_conversation_or_stale_dom(self):
        self.db.override = "wrong"
        self.assertFalse(hs.search(self.db, ".", ["test"])["ok"])
        self.db.stale = True
        self.assertFalse(hs.export_history(self.db, "test", self.path)["ok"])
        self.assertEqual(self.db.scans, ["test"])
        self.assertFalse(self.path.exists())

    def test_incremental_no_overwrite(self):
        self.path.write_bytes(b"old")
        r = hs.export_history(self.db, "test", self.path, "m1")
        self.assertTrue(r["ok"] and r["restored"])
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(r["next_message_id"], "m2")
        data = json.loads(Path(r["path"]).read_text(encoding="utf-8"))
        self.assertEqual(data["messages"], self.db.messages[1:])
        again = hs.export_history(self.db, "test", self.path, "m2")
        self.assertEqual((again["count"], again["next_message_id"]), (0, "m2"))

    def test_incomplete_or_missing_anchor(self):
        r = hs.export_history(self.db, "orig", self.path, "unknown")
        self.assertFalse(r["ok"] or self.path.exists())
        self.db.complete = False
        self.assertTrue(hs.search(self.db, ".", ["orig"])["partial"])
        self.assertFalse(hs.export_history(self.db, "orig", self.path)["ok"])
        self.db.complete = True
        self.db.messages[1]["message_id"] = "m1"
        self.assertFalse(hs.export_history(self.db, "orig", self.path)["ok"])
        self.assertFalse(self.path.exists())

    def test_markdown(self):
        self.db.messages.append(dict(role="assistant", text="", kind="image", message_id="m3"))
        r = hs.export_history(self.db, "orig", self.path.with_suffix(".md"))
        body = Path(r["path"]).read_text(encoding="utf-8")
        self.assertIn("````\nA.b\n    代码\n```\n````", body)
        self.assertIn("assistant · m2", body)
        self.assertIn("[图片消息，未嵌入文件]", body)
        self.assertEqual(r["next_message_id"], "m3")


if __name__ == "__main__":
    unittest.main()
