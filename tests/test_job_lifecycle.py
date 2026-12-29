"""Submission, recovery, and MCP scheduling regressions. No real desktop calls."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import jobs, runtime, server as srv
from doubao_client_mcp.cdp_client import CancelledError, CDPError, NeedsChoice, StillRunning


class Desktop:
    def __init__(self):
        self.page = "orig"
        self.sent = []
        self._enter_attempted = False
        self.last_stop = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def current_conversation(self):
        return dict(conversation_id=self.page)

    def ask(self, question, conversation_id, model, **kwargs):
        self.page = conversation_id or "test%d" % len(self.sent)
        self.turn_context.update(started_at=1, conversation_id=self.page, question_hash="digest")
        self.on_turn_update()
        if question == "cancel-before":
            raise CancelledError("no send")
        if question == "failed-before":
            raise CDPError("disabled button")
        self._enter_attempted = True
        self.sent.append(question)
        if question == "cancel-unknown":
            raise CancelledError("no receipt")
        self.turn_context.update(confirmed=True, question_id="q")
        if model:
            self.turn_context["model"] = model + " Full"
        self.on_turn_update()
        if question.startswith("cancel"):
            self.last_stop = dict(stopped=question == "cancel-stopped")
            raise CancelledError("after send")
        if question == "choice":
            raise NeedsChoice("pick", conversation_id=self.page, choices=[{"index": 1}])
        raise StillRunning("wait", conversation_id=self.page)

    def wait_for_answer(self, conversation_id, **kwargs):
        self.page = conversation_id
        return dict(status="done", answer="complete")


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Desktop()
        for guard in [patch.dict(os.environ, DOUBAO_CDP_PORT="9222", DOUBAO_ISOLATED="0",
                                 DOUBAO_DESKTOP="interactive",
                                 DOUBAO_MCP_USAGE="0", DOUBAO_MCP_SCREENSHOTS="0",
                                 DOUBAO_MCP_LOCK_DIR=tmp.name, DOUBAO_MCP_STATE_DIR=tmp.name),
                      patch.object(srv, "client", return_value=self.db)]:
            guard.start()
            self.addCleanup(guard.stop)

    def test_batch_empty_item_key(self):
        args = dict(tasks=[dict(question="one", request_id="")], request_id="batch")
        first = srv._invoke("doubao_batch", args)
        self.assertEqual(first, srv._invoke("doubao_batch", args))
        self.assertEqual(self.db.sent, ["one"])

    def test_sync_recovery(self):
        args = dict(question="one", conversation_id="orig")
        self.assertEqual(srv._invoke("doubao_ask", args)["status"], "running")
        self.assertFalse(srv._invoke("doubao_ask", dict(args, question="two"))["ok"])
        self.assertEqual(self.db.sent, ["one"])
        self.assertEqual(srv._invoke("doubao_wait", dict(conversation_id="orig"))["status"], "done")
        self.assertTrue(srv._invoke("doubao_ask", dict(args, question="two"))["ok"])

    def test_failed_before_send(self):
        for q in ("failed-before", "cancel-before"):
            args = dict(question=q, conversation_id="orig", request_id=q)
            if q.startswith("cancel"):
                with self.assertRaises(CancelledError):
                    srv._invoke("doubao_ask", args)
            else:
                self.assertFalse(srv._invoke("doubao_ask", args)["ok"])
            replay = srv._invoke("doubao_ask", args)
            self.assertFalse(replay["ok"])
            self.assertIn(replay["status"], jobs.FINAL)
            self.assertFalse(jobs.active("orig"))
        self.assertFalse(self.db.sent)
        with self.assertRaises(CancelledError):
            srv._invoke("doubao_ask", dict(question="cancel-before", conversation_id="orig"))
        self.assertFalse(runtime.load_turn("orig"))

    def test_cancel_after_enter(self):
        for q, expected in (("cancel-unknown", "send_unknown"), ("cancel-stopped", "cancelled"),
                            ("cancel-running", "running")):
            args = dict(question=q, conversation_id=q, request_id=q)
            with self.assertRaises(CancelledError):
                srv._invoke("doubao_ask", args)
            replay = srv._invoke("doubao_ask", args)
            self.assertEqual(replay["status"], expected)
            self.assertEqual(bool(jobs.active(q)), expected != "cancelled")
            if expected == "running":
                r = srv._invoke("doubao_wait", dict(task_id=replay["task_id"]))
                self.assertEqual(r["answer"], "complete")
        self.assertEqual(len(self.db.sent), 3)

    def test_batch_stops_at_panel_but_cache_reads_continue(self):
        tasks = [dict(question=q) for q in ("choice", "never")]
        r = srv._invoke("doubao_batch", dict(tasks=tasks))
        self.assertEqual((r["status"], r["remaining"]), ("awaiting_choice", 1))
        self.assertEqual(self.db.sent, ["choice"])
        job, _ = jobs.reserve({}, "cached")
        job.update({}, dict(ok=True, status="done"))
        ids = [r["results"][0]["task_id"], job.id]
        cache = srv._invoke("doubao_collect", dict(task_ids=ids, refresh=False))
        self.assertEqual((cache["remaining"], cache["done"]), (0, 1))
        with patch.dict(os.environ, DOUBAO_ISOLATED="1", DOUBAO_CDP_PORT="9333"), \
                patch.object(srv, "client", side_effect=AssertionError("unexpected client")), \
                patch.object(srv.instances, "verify_instance", side_effect=AssertionError("desktop")):
            cached, fresh = jobs.reserve({}, "cached")
            self.assertTrue(fresh)
            cached.update({}, dict(ok=True, status="done", answer="isolated"))
            out = srv._invoke("doubao_collect", dict(task_ids=[cached.id]))
            self.assertEqual(out["status"], "done")
            self.assertEqual(out["results"][0]["answer"], "isolated")

    def test_same_port_separate_jobs_and_turns(self):
        modes = [("interactive", "0"), ("interactive", "1"), ("background", "0")]
        handles = []
        for index, (desktop, isolated) in enumerate(modes):
            with patch.dict(os.environ, DOUBAO_CDP_PORT="9444", DOUBAO_DESKTOP=desktop,
                            DOUBAO_ISOLATED=isolated):
                self.assertEqual(jobs.listing()["tasks"], [])
                self.assertFalse(runtime.load_turn("same"))
                job, fresh = jobs.reserve({"question": "sample"}, "same-key")
                self.assertTrue(fresh)
                job.update({"conversation_id": "same", "confirmed": True},
                           dict(ok=True, status="running"))
                handles.append(job.id)
                runtime.save_turn(dict(conversation_id="same", question_id=str(index)))
        self.assertEqual(len(set(handles)), len(modes))
        for index, (desktop, isolated) in enumerate(modes):
            with patch.dict(os.environ, DOUBAO_CDP_PORT="9444", DOUBAO_DESKTOP=desktop,
                            DOUBAO_ISOLATED=isolated):
                local, fresh = jobs.reserve({"question": "sample"}, "same-key")
                self.assertFalse(fresh)
                self.assertEqual(local.id, handles[index])
                self.assertEqual(jobs.active("same").id, handles[index])
                self.assertEqual(runtime.load_turn("same")["question_id"], str(index))
                foreign = handles[index - 1]
                with self.assertRaises(ValueError):
                    srv._invoke("doubao_task", dict(task_id=foreign))
                self.assertFalse(jobs.forget(foreign)["forgotten"])

    def test_model_selection(self):
        r = srv._invoke("doubao_compare", dict(models=["A", "B"], question="test"))
        self.assertEqual([(v["requested_model"], v["model"]) for v in r["results"]],
                         [("A", "A Full"), ("B", "B Full")])

    def test_stats_follow_reply_and_id_release(self):
        seen = []
        def record(*args):
            self.assertNotIn(6, srv._INFLIGHT)
            seen.append(args[:2])
        srv._INFLIGHT.add(6)
        with patch.object(srv, "_send", lambda event: seen.append(event["id"])), \
                patch.object(srv.usage, "record", record), \
                patch.dict(srv.DISPATCH, doubao_tasks=lambda a, c: {"ok": True}):
            srv._handle_tool_call(6, {"name": "doubao_tasks"})
            srv._INFLIGHT.add(6)
            srv._mark_cancelled(6)
            srv._handle_tool_call(6, {"name": "doubao_tasks"})
        self.assertEqual(seen, [6, ("doubao_tasks", "done"), 6, ("doubao_tasks", "cancelled")])

    def test_cache_progress_and_duplicate_id(self):
        # Exercise the cache during a busy desktop call. Do not time SQLite's
        # first schema creation as if it were time spent waiting for a worker.
        jobs.listing()
        events = []
        entered, release, done = threading.Event(), threading.Event(), threading.Event()

        def slow(args, cancel):
            entered.set()
            release.wait(30)
            return dict(ok=True)

        def reply(message):
            events.append(message)
            if message.get("id") == 2:
                done.set()

        with patch.dict(srv.DISPATCH, doubao_status=slow), patch.object(srv, "_send", reply), \
                ThreadPoolExecutor(max_workers=1) as rpc, ThreadPoolExecutor(max_workers=1) as cache:
            def send(mid, method, name):
                req = dict(jsonrpc="2.0", id=mid, method=method, params=dict(name=name))
                srv._dispatch_request(req, rpc, cache)
            try:
                send(0, "tools/call", "doubao_status")
                self.assertTrue(entered.wait(10))
                send(0, "ping", "")
                send(0, "tools/call", "doubao_tasks")
                send(2, "tools/call", "doubao_tasks")
                self.assertTrue(done.wait(10))
                self.assertFalse(release.is_set())
            finally:
                release.set()
        self.assertEqual([e["id"] for e in events], [None, None, 2, 0])
        self.assertEqual([e["error"]["code"] for e in events[:2]], [-32600, -32600])
        self.assertNotIn(0, srv._INFLIGHT)


if __name__ == "__main__":
    unittest.main()
