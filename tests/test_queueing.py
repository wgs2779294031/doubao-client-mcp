"""Queue integration with synthetic prompts and an explicitly disconnected desktop."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import jobs, queue_store, queueing, server as api
from doubao_client_mcp.cdp_client import CDPError, CancelledError


class QueueTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=str(ROOT / "build"))
        self.addCleanup(tmp.cleanup)
        self.clock = 0
        self.steps = []
        self.tasks = [dict(question="synthetic-" + str(i), mode="chat") for i in range(2)]
        self.launch = Mock(return_value=dict(ok=True, usable=True, desktop_verified=True))
        self.listener = Mock(return_value=(11, 111))
        self.refresh = Mock(side_effect=self.poll)
        self.send = Mock(side_effect=self.submit)
        for guard in (
            patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=tmp.name, DOUBAO_MCP_LOCK_DIR=tmp.name,
                       DOUBAO_CDP_PORT="47778", DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1"),
            patch.object(api, "client", side_effect=AssertionError("unexpected client")),
            patch.object(api.idle, "record_activity"),
            patch.object(api, "tool_doubao_launch", self.launch),
            patch.object(queueing.win_listener, "identity", self.listener),
            patch.object(queueing.instances, "verified_identity", return_value=(11, 111)),
            patch.object(api, "tool_doubao_task", self.refresh),
            patch.dict(api.DISPATCH, doubao_ask=self.send),
            patch.object(queueing.time, "monotonic", lambda: self.clock)
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def submit(self, args, cancel):
        self.assertTrue(args["background"])
        job, fresh = jobs.reserve(args, args["request_id"])
        self.assertTrue(fresh)
        self.steps.append("send")
        self.clock += 2
        return job.update(dict(confirmed=True, conversation_id="test-" + job.id, question_id="question"),
                          dict(ok=True, status="running"))

    def poll(self, task_id, action, budget, cancel):
        self.assertEqual(action, "refresh")
        self.assertGreater(budget, 0)
        self.assertLessEqual(budget, 15)
        self.steps.append("read")
        job = jobs.get(task_id)
        return job.update(job.context, dict(ok=True, status="done", answer="result-" + task_id))

    def call(self, **args):
        args.setdefault("request_id", "sample")
        api._validate_args("doubao_queue", args)
        return api._invoke("doubao_queue", args)

    def test_stage_and_replay(self):
        r = self.call(action="stage", tasks=self.tasks)
        self.assertFalse(r["inputs_saved"])
        self.assertEqual(r["status"], "staged")
        self.assertEqual(self.call()["status"], "inputs_required")
        self.assertNotIn("synthetic-", json.dumps(self.call(action="list")))
        self.launch.assert_not_called()
        out = self.call(tasks=self.tasks)
        self.assertEqual(self.steps, ["send", "read", "send", "read"])
        self.assertEqual((out["status"], out["done"], out["remaining"]), ("done", 2, 0))
        self.assertEqual([t["index"] for t in out["results"]], [0, 1])
        self.launch.reset_mock()
        self.assertEqual(self.call(), out)
        self.assertEqual(self.call(action="get"), out)
        self.assertEqual(self.call(tasks=self.tasks), out)
        self.launch.assert_not_called()
        self.assertEqual(self.call(action="list")["queues"][0]["registered"], 2)
        with self.assertRaisesRegex(ValueError, "另一份"):
            self.call(tasks=list(reversed(self.tasks)))
        self.assertTrue(self.call(action="forget")["forgotten"])
        self.assertEqual(len(jobs.listing()["tasks"]), 2)

    def test_deadline_then_collect_without_inputs(self):
        out = self.call(tasks=self.tasks, timeout=1)
        self.assertEqual(out["status"], "running")
        self.assertEqual(self.steps, ["send"])
        self.assertTrue(out["results"][0]["time_budget_exhausted"])
        self.assertEqual(self.call()["status"], "inputs_required")
        self.assertEqual(self.steps, ["send", "read"])
        self.assertEqual(self.call(tasks=self.tasks)["done"], 2)
        self.assertEqual(self.steps, ["send", "read", "send", "read"])

    def test_disconnected_restart_then_single_retry(self):
        tid = self.call(tasks=self.tasks, timeout=1)["results"][0]["task_id"]
        self.launch.reset_mock()
        self.listener.return_value = None
        self.refresh.side_effect = [dict(ok=False, status="error"), dict(ok=True, status="done")]
        self.assertTrue(api._invoke("doubao_resume", dict(task_id=tid))["ok"])
        self.assertEqual((self.launch.call_count, self.refresh.call_count, self.send.call_count), (2, 2, 1))
        self.refresh.side_effect = None
        self.refresh.return_value = dict(ok=False, status="error")
        self.assertFalse(api._invoke("doubao_resume", dict(task_id=tid))["ok"])
        self.assertEqual(self.refresh.call_count, 4)

    def test_login_and_cancellation_before_dispatch(self):
        self.launch.return_value = dict(ok=False, status="login_required", error="login")
        self.assertEqual(self.call(tasks=self.tasks)["status"], "login_required")
        self.send.assert_not_called()
        self.assertFalse(jobs.listing()["tasks"])
        with self.assertRaises(CancelledError):
            api._invoke("doubao_queue", dict(request_id="sample", tasks=self.tasks), lambda: True)
        self.send.assert_not_called()

    def test_choice_and_error_do_not_skip(self):
        q = queue_store.open_queue("sample", self.tasks)
        first, _ = jobs.reserve({}, q.key(0))
        ctx = dict(confirmed=True, conversation_id="synthetic")
        first.update(ctx, dict(ok=True, status="awaiting_choice", panel_id="fake"))
        out = self.call(tasks=self.tasks, continue_on_error=True)
        self.assertEqual(out["status"], "awaiting_choice")
        self.assertEqual(self.steps, [])
        first.update(ctx, dict(ok=False, status="failed"))
        self.assertFalse(self.call(tasks=self.tasks)["ok"])
        self.assertEqual(self.steps, [])
        out = self.call(tasks=self.tasks, continue_on_error=True)
        self.assertEqual((out["status"], out["done"]), ("partial", 1))
        self.assertFalse(out["ok"])
        self.assertEqual(self.steps, ["send", "read"])
        jobs.forget(first.id)
        with self.assertRaisesRegex(ValueError, "遗忘"):
            self.call(tasks=self.tasks)
        self.assertEqual(self.steps, ["send", "read"])

    def test_saved_plan_not_decrypted_for_status(self):
        def codec(data, decrypt=False):
            return data[::-1]
        with patch.object(queue_store, "_dpapi", side_effect=codec) as seal:
            self.call(action="stage", tasks=self.tasks, save_inputs=True)
            seal.reset_mock()
            self.assertTrue(self.call(action="get")["inputs_saved"])
            seal.assert_not_called()
            out = self.call()
            self.assertEqual(out["done"], 2)
            self.assertFalse(out["inputs_saved"])
            self.assertEqual(seal.call_count, 1)
            self.assertIsNone(queue_store.open_queue("sample").tasks)

    def test_ownership_failure_and_cached_results(self):
        tid = self.call(tasks=self.tasks, timeout=1)["results"][0]["task_id"]
        with patch.object(queueing.instances, "verified_identity", side_effect=CDPError("changed")):
            with self.assertRaisesRegex(CDPError, "changed"):
                api._invoke("doubao_resume", dict(task_id=tid))
        self.refresh.assert_not_called()
        self.poll(tid, "refresh", 5, None)
        self.listener.reset_mock()
        self.assertEqual(api._invoke("doubao_resume", dict(task_id=tid))["status"], "done")
        self.listener.assert_not_called()

    def test_invalid_batch_rejected_as_a_whole(self):
        for invalid in [dict(request_id="other"), dict(timeout=20), dict(model="M", strategy="auto"),
                        dict(background=False), dict(preferred=[]), dict(extra=1), dict(question="  ")]:
            with self.assertRaises(ValueError):
                self.call(tasks=[self.tasks[0], dict(self.tasks[1], **invalid)])
        with self.assertRaisesRegex(ValueError, "内部"):
            api._validate_args("doubao_ask", dict(question="ok", request_id="q:" + "a"*32 + ":0"))
        with self.assertRaises(ValueError):
            self.call(tasks=self.tasks, timeout=0)
        self.send.assert_not_called()
        self.assertFalse(queue_store.listing()["queues"])


if __name__ == "__main__":
    unittest.main()
