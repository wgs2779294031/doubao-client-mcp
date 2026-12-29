"""MCP cancellation detaches. Only an explicit cancellation may stop a verified turn."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_turns import Page, user
else:
    from test_turns import Page, user
from doubao_client_mcp import server as srv, jobs, turn


class Client(Page):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Safety(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build"
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=str(root))
        self.addCleanup(tmp.cleanup)
        self.db = Client()
        self.db.page = "original"
        self.db.rows = [user("question", "sample")]
        self.db.state = dict(working=True, break_visible=True)
        for guard in (patch.dict(os.environ, DOUBAO_CDP_PORT="41808", DOUBAO_ISOLATED="0",
                                 DOUBAO_DESKTOP="interactive", DOUBAO_MCP_USAGE="0",
                                 DOUBAO_MCP_LOCK_DIR=tmp.name, DOUBAO_MCP_STATE_DIR=tmp.name),
                      patch.object(srv, "DoubaoCDP", return_value=self.db)):
            guard.start()
            self.addCleanup(guard.stop)
        self.job, _ = jobs.reserve({}, "sample")
        self.ctx = dict(conversation_id="test", question_hash=turn.fingerprint("sample"), restore=True)

    def test_cancel_during_resume_keeps_stream_then_explicit_stop(self):
        self.ctx.update(confirmed=True, question_id="question")
        self.job.update(self.ctx, dict(ok=True, status="running"))
        with self.assertRaises(srv.CancelledError):
            srv._invoke("doubao_resume", dict(task_id=self.job.id), lambda: self.db.page == "test")
        self.db.stop_generation.assert_not_called()
        self.assertEqual(self.db.page, "original")
        self.assertEqual(jobs.get(self.job.id).result["status"], "running")
        stopped = srv._invoke("doubao_task", dict(task_id=self.job.id, action="cancel"))
        self.assertTrue(stopped["stopped"])
        self.assertEqual(stopped["status"], "cancelled")
        self.db.stop_generation.assert_called_once()

    def test_blocked_during_dispatch_requires_verified_question(self):
        self.job.update(self.ctx, dict(ok=True, status="blocked"))
        args = dict(task_id=self.job.id, action="recover", conversation_id="test", timeout=0)
        self.db.rows = [user("other", "different")]
        result = srv._invoke("doubao_task", args)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "blocked")
        self.db.rows = [user("question", "sample")]
        recovered = srv._invoke("doubao_task", args)
        self.assertEqual(recovered["status"], "running")
        self.assertEqual(recovered["question_id"], "question")
        self.assertEqual(self.db.sent, [])


if __name__ == "__main__":
    unittest.main()
