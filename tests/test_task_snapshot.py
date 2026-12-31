"""Offline receipt snapshots. Never touch the configured user store or desktop."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import jobs, queue_store, runtime, task_snapshot


PORT = 9777


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "记录 %23 # private"
        env = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=str(self.root),
                         DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="0", DOUBAO_CDP_PORT=str(PORT))
        env.start()
        self.addCleanup(env.stop)
        self.db = self.root / "background" / "turns.sqlite3"

    def test_missing_store_and_mode_isolation(self):
        empty = task_snapshot.snapshot(PORT)
        self.assertTrue(empty["known"])
        self.assertFalse(empty["has_unfinished"])
        self.assertFalse(self.root.exists())
        for isolated in ("0", "1"):
            with patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED=isolated):
                jobs.reserve({})
                self.assertTrue(task_snapshot.snapshot(PORT)["has_unfinished"])
        self.assertEqual(task_snapshot.snapshot(PORT), empty)
        self.assertFalse(self.db.parent.exists())
        self.db.parent.mkdir()
        self.assertEqual(task_snapshot.snapshot(PORT), empty)
        self.assertFalse(self.db.exists())

    def test_turn_only_does_not_bootstrap_jobs_or_modify_receipts(self):
        runtime.save_turn(dict(conversation_id="private-chat"))
        before = self.db.read_bytes()
        with task_snapshot.read_database() as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM turns")
        out = task_snapshot.snapshot(PORT)
        self.assertEqual(out["pending_turns"], 1)
        self.assertEqual(out["uncollected"], 1)
        self.assertEqual(out["tasks"], [])
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_local_only_counts_redaction_and_limit(self):
        for i, status in enumerate(("running", "blocked", "awaiting_choice", "send_unknown",
                                    "private-new-status", "done", "cancelled", "failed")):
            job, _ = jobs.reserve(dict(question="private"), "private-request-%d" % i)
            job.update(dict(conversation_id="private-chat-%d" % i, model="private-model"),
                       dict(status=status, answer="private-answer", progress="private-text"))
        pending, _ = jobs.reserve({})
        runtime.save_turn(dict(conversation_id="private-chat-0"))
        runtime.save_turn(dict(conversation_id="private-another"))
        before = self.db.read_bytes()
        out = task_snapshot.snapshot(PORT)
        self.assertEqual((out["running"], out["waiting"], out["uncertain"]), (1, 2, 3))
        self.assertEqual((out["uncollected"], out["pending_turns"]), (7, 1))
        self.assertEqual(len(out["tasks"]), 6)
        self.assertIn(dict(task_id=pending.id, status="dispatching"), out["tasks"])
        self.assertNotIn("private", json.dumps(out))
        self.assertEqual(task_snapshot.snapshot(PORT, 1), dict(out, tasks=out["tasks"][:1]))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(out["has_unfinished"], jobs.has_unfinished())

    def test_bound_and_forgotten_slots_are_never_queued_twice(self):
        q = queue_store.open_queue("private-key", [dict(question="private")] * 5)
        for i, status in enumerate(("done", "failed", "running", "running")):
            job, _ = jobs.reserve({}, q.key(i))
            job.update({}, dict(status=status))
        jobs.forget(job.id)
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9778"):
            jobs.reserve({})
            queue_store.open_queue("private-other", [{}])
            runtime.save_turn(dict(conversation_id="private-chat"))
        with patch.object(queue_store, "_dpapi", side_effect=AssertionError):
            out = task_snapshot.snapshot(PORT)
        self.assertEqual(out["uncollected"], 1)
        self.assertEqual(out["queues"], dict(unfinished=1, queued=1, missing=1,
                         items=[dict(total=5, finished=2, queued=1, missing=1)]))
        self.assertNotIn("private", json.dumps(out))
        self.assertNotIn(q.id, json.dumps(out))
        queue_store.open_queue("private-staged", [{}])
        self.assertEqual(task_snapshot.snapshot(PORT, 0)["queues"],
                         dict(unfinished=2, queued=2, missing=1, items=[]))
        q.lookup(2).update({}, dict(status="done"))
        self.assertFalse(task_snapshot.snapshot(PORT)["has_unfinished"])
        self.assertFalse(jobs.has_unfinished())

    def test_unreadable_locked_or_broken_store_is_unknown(self):
        unknown = dict(known=False, source="local_receipts")
        jobs.reserve({})
        with patch.object(sqlite3, "connect", side_effect=PermissionError("private")):
            self.assertEqual(task_snapshot.snapshot(PORT), unknown)
        with runtime.database() as conn:
            conn.execute("BEGIN EXCLUSIVE")
            self.assertEqual(task_snapshot.snapshot(PORT), unknown)
        self.db.write_bytes(b"private-corruption")
        self.assertEqual(task_snapshot.snapshot(PORT), unknown)

    def test_blocked_state_directory_is_not_an_empty_store(self):
        self.root.mkdir()
        self.db.parent.touch()
        self.assertFalse(task_snapshot.snapshot(PORT)["known"])

    @unittest.skipUnless(os.name == "nt", "Windows client store")
    def test_nonstandard_wal_is_left_untouched(self):
        jobs.reserve({})
        with runtime.database() as conn:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
        self.assertFalse(task_snapshot.snapshot(PORT)["known"])
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])


if __name__ == "__main__":
    unittest.main()
