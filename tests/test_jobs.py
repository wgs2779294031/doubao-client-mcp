"""Background tasks, idempotent submission and port scoping without a real account."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from doubao_client_mcp import server as srv, jobs
from doubao_client_mcp.cdp_client import StillRunning, CancelledError


class Window:
    sent = []
    current = None
    def __enter__(self):
        return self

    def __exit__(self,*args):
        return False

    def open_conversation(self,cid):
        self.current = cid

    def current_conversation(self):
        return dict(conversation_id=self.current)

    def ask(self, question, timeout, **kwargs):
        assert timeout==0
        self.sent.append(question)
        self.current = "test" + str(len(self.sent))
        self.turn_context.update(conversation_id=self.current, confirmed=True,
                                 question_id="q"+self.current, baseline={"file":123})
        self.on_turn_update()
        raise StillRunning("running",conversation_id=self.current)

    def wait_for_answer(self,conversation_id,**kwargs):
        self.open_conversation(conversation_id)
        assert self.turn_context["question_id"]=="q"+self.current
        assert self.turn_context["baseline"]=={"file":123}
        return dict(status="done",answer="answer"+self.current,artifacts=[])


class Tests(unittest.TestCase):
    def setUp(self):
        Window.sent = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in [patch.dict(os.environ,DOUBAO_CDP_PORT="9222",DOUBAO_MCP_STATE_DIR=tmp.name,
                             DOUBAO_MCP_LOCK_DIR=tmp.name,DOUBAO_ISOLATED="0"),
                  patch.object(srv,"DoubaoCDP",Window)]:
            p.start()
            self.addCleanup(p.stop)

    def test_recover(self):
        args = dict(background=True,question="A",request_id="unique-key")
        receipt = srv._invoke("doubao_ask",args)
        task = receipt["task_id"]
        self.assertEqual(receipt["status"],"running")
        self.assertEqual(srv._invoke("doubao_ask",args),receipt)
        self.assertEqual(Window.sent,["A"])
        args["question"]="B"
        with self.assertRaises(ValueError):
            srv._invoke("doubao_ask",args)
        self.assertEqual(jobs.get(task).view(),receipt)
        args = dict(task_id=task,action="refresh")
        r=srv._invoke("doubao_task",args)
        self.assertEqual((r["status"],r["answer"]),("done","answertest1"))
        with patch.object(srv,"client",side_effect=AssertionError("should use the cache")):
            self.assertEqual(srv._invoke("doubao_task",args),r)
            self.assertEqual(srv._invoke("doubao_wait",dict(task_id=task)),r)
        self.assertNotIn("baseline",jobs.get(task).context)
        with patch.dict(os.environ,DOUBAO_CDP_PORT="9333"):
            self.assertEqual(jobs.listing()["tasks"],[])
            with self.assertRaises(ValueError):
                jobs.get(task)
        self.assertTrue(srv._invoke("doubao_task",dict(task_id=task,action="forget"))["forgotten"])
        self.assertFalse(jobs.listing()["tasks"])

    def test_crashed_dispatch_is_not_treated_as_a_running_job(self):
        for action in ("wait", "refresh", "cancel"):
            with self.subTest(action=action):
                job, _ = jobs.reserve({}, action)
                info = dict(task_id=job.id)
                self.assertEqual(srv._invoke("doubao_task", info)["status"], "dispatching")
                with patch.object(srv, "client", side_effect=AssertionError("must not send")):
                    result = (srv._invoke("doubao_wait", info) if action == "wait"
                              else srv._invoke("doubao_task", dict(info, action=action)))
                self.assertEqual(result["status"], "send_unknown")
                self.assertFalse(result["ok"])
                self.assertEqual(result, jobs.get(job.id).view())
        self.assertEqual(Window.sent, [])

    def test_batch_and_order(self):
        args = dict(tasks=[dict(question=q) for q in ("a","b","c")],request_id="group")
        r = srv._invoke("doubao_batch",args)
        self.assertTrue(r["ok"])
        self.assertEqual(r,srv._invoke("doubao_batch",args))
        self.assertEqual(Window.sent,["a","b","c"])
        self.assertEqual(len(jobs.listing()["tasks"]),3)
        for item in reversed(r["results"]):
            done=srv._invoke("doubao_wait",dict(task_id=item["task_id"]))
            self.assertEqual(done["answer"],"answer"+item["conversation_id"])

    def test_compare_and_collect(self):
        args = dict(models=["Alpha", "Beta"], question="same", request_id="two")
        submitted = srv._invoke("doubao_compare", args)
        self.assertEqual(Window.sent, ["same", "same"])
        self.assertEqual(submitted, srv._invoke("doubao_compare", args))
        self.assertEqual([r["model"] for r in submitted["results"]], ["Alpha", "Beta"])
        tasks = submitted["task_ids"][::-1]
        cached = srv._invoke("doubao_collect", dict(task_ids=tasks, refresh=False))
        self.assertEqual(cached["status"], "running")
        self.assertEqual(cached["done"], 0)
        done = srv._invoke("doubao_collect", dict(task_ids=tasks))
        self.assertEqual((done["status"], done["done"]), ("done", 2))
        self.assertEqual([r["answer"] for r in done["results"]], ["answertest2", "answertest1"])
        self.assertEqual(Window.sent, ["same", "same"])
        mixed = srv._invoke("doubao_collect", dict(task_ids=["missing", tasks[0]]))
        self.assertEqual((mixed["ok"], mixed["done"], mixed["status"]), (False, 1, "partial"))
        with self.assertRaises(ValueError):
            srv._invoke("doubao_compare", dict(args, models=["Alpha", "Alpha "]))
        self.assertEqual(Window.sent, ["same", "same"])

    def test_recover_unknown_requires_matching_bubble(self):
        job, _ = jobs.reserve(dict(question="test"), "unknown")
        ctx = dict(question_hash=srv.turn.fingerprint("test"), prior_ids=[], baseline={"file":123})
        job.update(ctx, dict(ok=False, status="send_unknown"))
        args = dict(task_id=job.id, action="recover")
        with self.assertRaises(ValueError):
            srv._invoke("doubao_task", args)
        test = Window()
        test._checked_conversation = lambda cid: self.assertEqual(test.current, cid)
        test._nodes = lambda: [dict(role="user", id="qtest1", t="something else")]
        args["conversation_id"] = "test1"
        with patch.object(srv, "client", return_value=test):
            self.assertFalse(srv._invoke("doubao_task", args)["ok"])
            self.assertFalse(jobs.get(job.id).cid)
            test._nodes = lambda: [dict(role="user", id="qtest1", t="test")]
            final = srv._invoke("doubao_task", args)
            self.assertEqual((final["status"], final["answer"]), ("done", "answertest1"))
        self.assertEqual(Window.sent, [])

    def test_prevent_overlap(self):
        r=srv._invoke("doubao_ask",dict(background=True, question="first"))
        cid=r["conversation_id"]
        busy=srv._invoke("doubao_ask",dict(conversation_id=cid, question="second"))
        self.assertEqual(busy["pending_task_id"],r["task_id"])
        self.assertEqual(Window.sent,["first"])
        self.assertEqual(srv._invoke("doubao_wait",dict(conversation_id=cid))["task_id"],r["task_id"])
        self.assertFalse(jobs.active(cid))

    def test_cancel_before_batch(self):
        with self.assertRaises(CancelledError):
            srv._invoke("doubao_batch", {"tasks":[{"question":"stop"}]},lambda:True)
        self.assertFalse(Window.sent)


if __name__=="__main__":
    unittest.main()
