"""Queue persistence tests with synthetic inputs and a private database."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import jobs, queue_store as store


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DOUBAO_CDP_PORT="9777", DOUBAO_MCP_STATE_DIR=tmp.name,
                         DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0")
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(tmp.name) / "turns.sqlite3"
        self.sample_text = uuid.uuid4().hex
        self.tasks = [dict(question=self.sample_text, mode="chat"), dict(question="测试")]

    def test_order_digest_and_port(self):
        q = store.open_queue("one", self.tasks)
        self.assertEqual(q.count, 2)
        self.assertEqual(q.tasks, self.tasks)
        self.assertNotIn(self.sample_text.encode(), self.path.read_bytes())
        self.assertIsNone(store.open_queue("one").tasks)
        self.assertIsNone(q.lookup(0))
        self.assertNotEqual(q.key(0), q.key(1))
        same = [dict(reversed(list(t.items()))) for t in self.tasks]
        self.assertEqual(store.open_queue("one", same).key(0), q.key(0))
        for tasks in ([], [1], self.tasks[::-1], self.tasks[:1]):
            with self.assertRaises(ValueError):
                store.open_queue("one", tasks)
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9778"):
            self.assertFalse(store.listing()["queues"])
            with self.assertRaises(ValueError):
                store.open_queue("one")
            self.assertNotEqual(store.open_queue("one", self.tasks).id, q.id)
            with self.assertRaises(ValueError):
                q.lookup(0)
        self.assertEqual(store.listing()["queues"][0]["queue_id"], q.id)

    def test_crash_and_forget(self):
        q = store.open_queue("one", self.tasks)
        job, fresh = jobs.reserve(self.tasks[0], q.key(0))
        self.assertTrue(fresh)
        self.assertFalse(jobs.reserve(self.tasks[0], q.key(0))[1])
        self.assertEqual(store.open_queue("one").lookup(0).id, job.id)
        self.assertEqual(q.lookup(0).result["status"], "dispatching")
        job2, _ = jobs.reserve(self.tasks[1], q.key(1))
        jobs.forget(job2.id)  # No intermediate lookup or bind.
        with self.assertRaisesRegex(ValueError, "遗忘"):
            store.open_queue("one").lookup(1)
        with self.assertRaises(sqlite3.IntegrityError):
            jobs.reserve(self.tasks[1], q.key(1))
        self.assertEqual(store.listing()["queues"][0]["registered"], 2)
        self.assertTrue(store.forget("one")["forgotten"])
        self.assertFalse(store.forget("one")["forgotten"])
        self.assertEqual(jobs.get(job.id).id, job.id)
        with self.assertRaises(ValueError):
            q.lookup(0)
        self.assertNotEqual(store.open_queue("one", self.tasks).key(0), q.key(0))

    def test_last_child_clears_saved_inputs_without_queue_run(self):
        with patch.object(store, "_dpapi", side_effect=lambda b, decrypt=False: b[::-1]):
            for first_save in (True, False):
                key = "save-" + str(first_save)
                q = store.open_queue(key, self.tasks, first_save)
                j, _ = jobs.reserve({}, q.key(0))
                j.update({}, dict(ok=True, status="done"))
                self.assertEqual(store.open_queue(key).inputs_saved, first_save)
                last, _ = jobs.reserve({}, q.key(1))
                last.update({}, dict(ok=True, status="running"))
                self.assertEqual(store.open_queue(key).inputs_saved, first_save)
                jobs.get(last.id).update({}, dict(ok=True, status="done"))
                self.assertFalse(store.open_queue(key).inputs_saved)
                self.assertFalse(store.open_queue(key, self.tasks, True).inputs_saved)

    def test_no_plaintext_fallback(self):
        with patch.object(store, "_dpapi", side_effect=ValueError("DPAPI unavailable")):
            with self.assertRaisesRegex(ValueError, "DPAPI"):
                store.open_queue("one", self.tasks, True)
        self.assertEqual(store.listing()["queues"], [])
        self.assertNotIn(self.sample_text.encode(), self.path.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows current-user DPAPI")
    def test_dpapi(self):
        q = store.open_queue("one", self.tasks, True)
        self.assertTrue(store.listing()["queues"][0]["inputs_saved"])
        self.assertNotIn(self.sample_text.encode(), self.path.read_bytes())
        self.assertEqual(store.open_queue("one").tasks, self.tasks)
        with patch.object(store, "_dpapi", side_effect=ValueError("unavailable")):
            locked = store.open_queue("one")
            self.assertIsNone(locked.tasks)
            self.assertTrue(locked.inputs_error)
            self.assertEqual(store.open_queue("one", self.tasks).tasks, self.tasks)
        q.clear_inputs()
        self.assertIsNone(store.open_queue("one").tasks)
        self.assertFalse(store.open_queue("one", self.tasks, True).inputs_saved)


if __name__ == "__main__":
    unittest.main()
