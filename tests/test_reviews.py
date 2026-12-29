"""Synthetic MCP reviews through real queue, jobs, turn and replay handlers."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import jobs, queue_store, queueing, routing, runtime, server as api
from doubao_client_mcp.cdp_client import CDPError, NeedsChoice, SendUnknown, StillRunning
if __package__:
    from .workflow_fixtures import disposable_db
else:
    from workflow_fixtures import disposable_db


class Desktop:
    """No socket or browser. Synthetic time advances once per send and read."""
    def __init__(self):
        self.clock = 0
        self.attempts = []
        self.sends = []
        self.reads = []
        self.answers = ["观点甲", "观点乙", "汇总"]
        self.sources = [[], [], []]
        self.failure = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def current_conversation(self):
        return dict(conversation_id=self.turn_context["conversation_id"])

    def ask(self, question, **kwargs):
        self.attempts.append(kwargs)
        if self.failure:
            raise self.failure
        preferred = kwargs.get("preferred")
        if preferred:
            choice = routing.choose(["Alpha", "Beta", "Gamma"], preferred=preferred)
            if not choice["ok"]:
                raise CDPError(choice["error"])
            self.turn_context["model"] = choice["model"]
        self.clock += 1
        self.sends.append(dict(question=question, **kwargs))
        cid = "synthetic-%d" % len(self.sends)
        self.turn_context.update(confirmed=True, conversation_id=cid)
        raise StillRunning("pending", conversation_id=cid)

    def wait_for_answer(self, conversation_id, timeout, **kwargs):
        self.reads.append((conversation_id, timeout))
        self.clock += 1
        self.turn_context["answer_id"] = "reply-" + conversation_id
        return dict(answer=self.answers[int(conversation_id.split("-")[1]) - 1])

    def rich(self, db, cid, aid, expand):
        return dict(rich_status="ok", sources=self.sources[int(cid.split("-")[1]) - 1])


class ReviewTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.db = Desktop()
        self.panel = dict(request_id="reviews", question="合成问题", models=["Alpha", "Beta"])
        self.research = dict(request_id="search", question="合成问题")
        for guard in (
            disposable_db(state.name),
            patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=state.name, DOUBAO_MCP_LOCK_DIR=state.name,
                       DOUBAO_CDP_PORT="47778", DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1"),
            patch.object(api, "client", return_value=self.db),
            patch.object(api.rich, "collect_rich", side_effect=self.db.rich),
            patch.object(api, "tool_doubao_launch", return_value=dict(ok=True, usable=True, desktop_verified=True)),
            patch.object(queueing.win_listener, "identity", return_value=(11, 111)),
            patch.object(queueing.instances, "verified_identity", return_value=(11, 111)),
            patch.object(queueing.time, "monotonic", lambda: self.db.clock),
            patch.object(api.idle, "record_activity"),
            patch.object(api.usage, "record"),
            patch.object(api, "_log"),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def call(self, args, name="doubao_panel"):
        params = dict(name=name, arguments=args, _meta={api.MCP_PREFIX + "protocolVersion": api.MODERN})
        with patch.object(api, "_send") as send:
            api._handle_tool_call(43, params)
        send.assert_called_once()
        packet = send.call_args[0][0]
        self.assertEqual(packet["id"], 43)
        result = packet["result"]
        out = result["structuredContent"]
        self.assertEqual(out, json.loads(result["content"][0]["text"]))
        self.assertEqual(result["isError"], not out["ok"])
        return out

    def test_rejected_before_launch(self):
        for extra in (dict(request_id=" "), dict(question=""), dict(timeout=True), dict(timeout=0),
                      dict(models=["Alpha"]), dict(models=["Alpha", "Alpha"]), dict(models=["A ", "B"]),
                      dict(mode="other"), dict(env="cloud"), dict(synthesize=False, synthesis_model="Gamma"),
                      dict(web_search=True), dict(conversation_id="old"), dict(unknown=True)):
            with self.subTest(extra=extra):
                self.assertFalse(self.call(dict(self.panel, **extra))["ok"])
        self.assertFalse(self.call(self.research)["ok"])
        self.assertFalse(self.call(dict(self.research, web_search=False), "doubao_research")["ok"])
        api.tool_doubao_launch.assert_not_called()
        self.assertFalse(self.db.attempts)

    def test_independent_turns_and_replay(self):
        args = dict(self.panel, mode="work", env="cloud", synthesis_model="Gamma", timeout=16)
        out = self.call(args)
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["workflow"], "panel")
        self.assertEqual([s["preferred"] for s in self.db.sends], [["Alpha"], ["Beta"], ["Gamma"]])
        self.assertEqual([s["mode"] for s in self.db.sends], ["work", "work", "chat"])
        self.assertEqual([s["env"] for s in self.db.sends], ["cloud", "cloud", None])
        for s in self.db.sends:
            self.assertIsNone(s["conversation_id"])
            self.assertEqual(s["timeout"], 0)
        self.assertEqual([s["question"] for s in self.db.sends[:2]], ["合成问题"] * 2)
        prompt = self.db.sends[2]["question"]
        self.assertIn("观点甲", prompt)
        self.assertIn("观点乙", prompt)
        self.assertNotIn("synthetic-", prompt)
        receipts = out["results"] + [out["synthesis"]]
        self.assertEqual(len({r["conversation_id"] for r in receipts}), 3)
        self.assertEqual([r["model"] for r in receipts], ["Alpha", "Beta", "Gamma"])
        api.tool_doubao_launch.reset_mock()
        self.assertEqual(self.call(args), out)
        self.assertFalse(self.call(dict(args, question="变更问题"))["ok"])
        api.tool_doubao_launch.assert_not_called()
        self.assertEqual(len(self.db.sends), 3)

    def test_summary_cannot_be_forgotten_separately(self):
        out = self.call(self.panel)
        parent, child = out["queue_request_id"], out["synthesis_request_id"]
        summary = self.call(dict(action="get", request_id=child), "doubao_queue")
        self.assertEqual(summary["results"][0]["task_id"], out["synthesis"]["task_id"])
        rejected = self.call(dict(action="forget", request_id=child), "doubao_queue")
        self.assertFalse(rejected["ok"])
        self.assertIn("主队列", rejected["error"])
        self.assertEqual(self.call(self.panel), out)
        self.assertEqual(len(self.db.sends), 3)
        self.assertTrue(self.call(dict(action="forget", request_id=parent), "doubao_queue")["forgotten"])
        self.assertFalse(queue_store.forget(parent)["forgotten"])
        self.assertFalse(queue_store.listing()["queues"])
        with runtime.database() as db:
            self.assertFalse(db.execute("SELECT 1 FROM queue_slots").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM queue_summaries").fetchone())
        for receipt in out["results"] + [out["synthesis"]]:
            self.assertEqual(jobs.get(receipt["task_id"]).view()["answer"], receipt["answer"])

    def test_forget_failure_rolls_back_both_queues_and_slots(self):
        tasks = [dict(question="测试")]
        parent = queue_store.open_queue("main", tasks)
        key = "summary/" + parent.id
        child = queue_store.open_queue(key, tasks, parent_id=parent.id)
        with runtime.database() as db:
            db.execute("""CREATE TRIGGER fail_forget BEFORE DELETE ON queues
                          WHEN OLD.request_id='main'
                          BEGIN SELECT RAISE(ABORT,'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            queue_store.forget("main")
        self.assertEqual(len(queue_store.listing()["queues"]), 2)
        self.assertIsNone(parent.lookup(0))
        self.assertIsNone(child.lookup(0))
        with self.assertRaises(queue_store.QueueError):
            queue_store.forget(key)

    def test_same_named_manual_queue_is_not_adopted(self):
        tasks = [dict(question="手工任务")]
        parent = queue_store.open_queue("main", tasks)
        key = "summary/" + parent.id
        manual = queue_store.open_queue(key, tasks)
        with self.assertRaises(queue_store.QueueError):
            queue_store.open_queue(key, tasks, parent_id=parent.id)
        self.assertTrue(queue_store.forget("main")["forgotten"])
        self.assertEqual(queue_store.open_queue(key).id, manual.id)
        self.assertIsNone(manual.lookup(0))
        self.assertTrue(queue_store.forget(key)["forgotten"])

    def test_summary_requires_matching_live_parent_on_same_port(self):
        tasks = [dict(question="测试")]
        parent = queue_store.open_queue("main", tasks)
        key = "summary/" + parent.id
        with self.assertRaises(queue_store.QueueError):
            queue_store.open_queue("summary/other", tasks, parent_id=parent.id)
        with patch.dict(os.environ, DOUBAO_CDP_PORT="47779"):
            with self.assertRaises(queue_store.QueueError):
                queue_store.open_queue(key, tasks, parent_id=parent.id)
            self.assertFalse(queue_store.listing()["queues"])
        child = queue_store.open_queue(key, tasks, parent_id=parent.id)
        self.assertEqual(queue_store.open_queue(key, tasks, parent_id=parent.id).id, child.id)
        with self.assertRaises(queue_store.QueueError):
            queue_store.open_queue("summary/" + child.id, tasks, parent_id=child.id)
        queue_store.forget("main")
        with self.assertRaises(queue_store.QueueError):
            queue_store.open_queue(key, tasks, parent_id=parent.id)
        self.assertFalse(queue_store.listing()["queues"])

    def test_same_id_cannot_add_charged_summary(self):
        args = dict(self.panel, synthesize=False)
        first = self.call(args)
        self.assertEqual(first["status"], "done")
        self.assertEqual(self.call(dict(args, timeout=30, mode="chat")), first)
        with self.assertRaises(api.queue_store.QueueError):
            api._invoke("doubao_panel", self.panel)
        self.assertEqual(len(self.db.sends), 2)

    def test_same_id_cannot_change_summary_model_before_resume(self):
        args = dict(self.panel, timeout=4, synthesis_model="Gamma")
        self.assertEqual(self.call(args)["next_stage"], "synthesis")
        with self.assertRaises(api.queue_store.QueueError):
            api._invoke("doubao_panel", dict(args, synthesis_model="Beta"))
        self.assertEqual(len(self.db.sends), 2)

    def test_stage_budget_then_resume(self):
        args = dict(self.panel, timeout=4)
        first = self.call(args)
        self.assertEqual((first["status"], first["next_stage"]), ("pending", "synthesis"))
        self.assertEqual(self.db.reads, [("synthetic-1", 3), ("synthetic-2", 1)])
        self.assertEqual(len(self.db.sends), 2)
        self.assertEqual(self.call(args)["status"], "done")
        self.assertEqual(len(self.db.sends), 3)

    def test_pending_summary_reuses_task(self):
        args = dict(self.panel, timeout=5)
        first = self.call(args)
        self.assertEqual((first["status"], first["next_stage"]), ("running", "synthesis"))
        second = self.call(args)
        self.assertEqual(second["status"], "done")
        self.assertEqual(second["synthesis"]["task_id"], first["synthesis"]["task_id"])
        self.assertEqual(len(self.db.sends), 3)

    def test_research_coverage_and_scope(self):
        self.db.sources[0] = [dict(kind="citation", url="https://example.org/study")]
        self.db.sources[1] = [dict(kind="reference", url="https://example.org/other")]
        out = self.call(dict(self.research, web_search=True), "doubao_research")
        self.assertEqual(out["status"], "done", out)
        a, b, summary = self.db.sends
        self.assertNotEqual(a["question"], b["question"])
        for s in (a, b):
            self.assertTrue(s["web_search"])
            self.assertIn("合成问题", s["question"])
            self.assertNotIn("preferred", s)
        self.assertNotIn("web_search", summary)
        self.assertIn("待核查", summary["question"])
        self.assertEqual(out["evidence"]["missing_citations"], [2])
        self.assertFalse(out["evidence"]["fact_checked"])

    def test_repeated_url_is_not_independent_evidence(self):
        self.db.sources[0] = [dict(kind="citation", url="https://example.org/paper")]
        self.db.sources[1] = [dict(kind="link", url="https://example.org/paper#section")]
        out = self.call(dict(self.research, synthesize=False), "doubao_research")
        self.assertTrue(out["source_overlap"])
        self.assertFalse(out["evidence"]["fact_checked"])
        self.assertEqual(out["evidence"]["shared_sources"][0]["indices"], [1, 2])
        self.assertEqual(out["evidence"]["unique_sources"], [])

    def test_missing_sources_without_summary(self):
        self.db.sources[0] = [dict(kind="link", url="https://example.org/report")]
        out = self.call(dict(self.research, synthesize=False), "doubao_research")
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "insufficient_sources")
        self.assertEqual(out["evidence"]["missing_sources"], [2])
        self.assertNotIn("synthesis", out)
        self.assertEqual(len(self.db.sends), 2)

    def test_unavailable_model_cannot_fall_back(self):
        args = dict(self.panel, models=["Alpha", "Missing"])
        out = self.call(args)
        self.assertFalse(out["ok"])
        self.assertEqual(out["results"][1]["status"], "failed")
        self.assertNotIn("synthesis", out)
        self.assertEqual(self.call(args), out)
        self.assertEqual(len(self.db.attempts), 2)
        self.assertEqual(len(self.db.sends), 1)

    def test_summary_model_failure_keeps_answers(self):
        args = dict(self.panel, synthesis_model="Missing")
        out = self.call(args)
        self.assertFalse(out["ok"])
        self.assertEqual(out["next_stage"], "synthesis")
        self.assertEqual(out["synthesis"]["status"], "failed")
        self.assertEqual([row["answer"] for row in out["results"]], self.db.answers[:2])
        self.assertEqual(self.call(args), out)
        self.assertEqual(len(self.db.attempts), 3)
        self.assertEqual(len(self.db.sends), 2)

    def test_ambiguous_or_interactive_never_synthesizes(self):
        for status, exc in (("send_unknown", SendUnknown("unknown")),
                            ("awaiting_choice", NeedsChoice("choose", choices=["选项"]))):
            with self.subTest(status=status):
                self.db.failure = exc
                args = dict(self.panel, request_id=status)
                out = self.call(args)
                self.assertEqual(out["status"], status)
                self.assertNotIn("synthesis", out)
                self.assertEqual(out["results"][1]["status"], "queued")
                self.assertEqual(self.call(args), out)
        self.assertEqual(len(self.db.attempts), 2)

    def test_no_body_no_summary(self):
        self.db.answers = ["", ""]
        out = self.call(self.panel)
        self.assertEqual(out["status"], "no_answers")
        self.assertFalse(out["ok"])
        self.assertEqual(len(self.db.sends), 2)


if __name__ == "__main__":
    unittest.main()
