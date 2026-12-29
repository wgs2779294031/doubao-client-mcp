"""Only synthetic windows and private temporary state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import server as srv
from doubao_client_mcp import runtime
from doubao_client_mcp.cdp_client import StillRunning, CancelledError, NeedsChoice


class DB:
    page = "test0"
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def current_conversation(self):
        return dict(conversation_id=self.page, title="test")

    def open_conversation(self, cid):
        self.page = cid

    def ask(self, question, **kw):
        self.page = kw["conversation_id"] or "test1"
        self.turn_context.update(conversation_id=self.page, baseline={"file": 1},
                                 started_at=1, question_id="new_id")
        self.on_turn_update()
        if question == "choice":
            raise NeedsChoice("pending", **self.choices(), conversation_id=self.page)
        raise StillRunning("running", conversation_id=self.page)

    def choices(self):
        return dict(question="Q", choices=[dict(title="yes", index=1)], step="", multi=False)

    def wait_for_answer(self, conversation_id, **kw):
        self.open_conversation(conversation_id)
        if kw["cancel_check"] and kw["cancel_check"]():
            raise CancelledError("cancelled")
        assert self.turn_context["question_id"] == "new_id"
        assert self.turn_context["baseline"] == {"file": 1}
        return dict(status="done", answer="right", artifacts=[])

    def pick_choice(self, choice, **kw):
        assert self.page == "test1" and kw["expected_panel"] == self.choices()
        return dict(mode="single", picked="yes")

    def _wait_reply(self, **kw):
        if kw["cancel_check"] and kw["cancel_check"]():
            raise CancelledError("cancelled")
        raise StillRunning("working", conversation_id=self.page)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        p = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=tmp.name, DOUBAO_MCP_LOCK_DIR=tmp.name,
                       DOUBAO_CDP_PORT="9222")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(srv, "DoubaoCDP", DB)
        p.start()
        self.addCleanup(p.stop)

    def test_states(self):
        r = srv.tool_doubao_ask("sample")
        self.assertEqual((r["ok"],r["status"]), (True,"running"))
        self.assertEqual(srv.tool_doubao_wait(r["conversation_id"])["answer"], "right")
        self.assertFalse(runtime.load_turn("test1"))
        f = self.tmp / "样例.csv"
        f.write_text("sample", encoding="utf8")
        r = srv.tool_doubao_ask_file("look",str(f))
        self.assertEqual((r["status"],r["conversation_id"]), ("running","test1"))
        with self.assertRaises(CancelledError):
            srv.DISPATCH["doubao_wait"]({"conversation_id":"test1"},lambda:True)

    def test_restore_recheck_and_timeout(self):
        db = DB()
        with patch.object(srv, "DoubaoCDP", lambda: db):
            r = srv.tool_doubao_ask("choice",restore=True)
            self.assertEqual((r["status"],db.page), ("awaiting_choice","test0"))
            args = dict(conversation_id=r["conversation_id"],choice="1",panel_id=r["panel_id"])
            self.assertEqual(srv.DISPATCH["doubao_choose"](args)["status"], "running")
            with self.assertRaises(CancelledError):
                srv.DISPATCH["doubao_choose"](args,lambda:True)
            args["panel_id"]="changed"
            self.assertEqual(srv.DISPATCH["doubao_choose"](args)["status"],"awaiting_choice")

    def test_real_dispatch_queues_and_cancels(self):
        started, release, entered = threading.Event(), threading.Event(), threading.Event()
        def first(a,c):
            started.set()
            release.wait(5)
            return {"ok": True}
        def second(a,c):
            entered.set()
            return {"ok": True}
        with patch.dict(srv.DISPATCH, doubao_wait=first,doubao_ask=second,doubao_choose=second):
            t = threading.Thread(target=srv._invoke,args=("doubao_wait",{}))
            t.start()
            try:
                self.assertTrue(started.wait(3))
                for name in ("doubao_choose", "doubao_ask"):
                    checks = iter((False,False,True))
                    with self.assertRaises(CancelledError):
                        srv._invoke(name, {}, lambda: next(checks,True))
                self.assertFalse(entered.is_set())
            finally:
                release.set()
                t.join(3)
            self.assertFalse(t.is_alive())
            srv._invoke("doubao_ask",{})
            self.assertTrue(entered.is_set())

    def test_cross_process_lock(self):
        with runtime.window_lock(9222):
            p = subprocess.run([sys.executable, "-c", """
from doubao_client_mcp.runtime import window_lock, CancelledError
checks=iter([False,True])
try:
    with window_lock(9222,lambda:next(checks,True)):
        raise AssertionError("A second process entered the same window")
except CancelledError:
    pass
with window_lock(9333):
    print("independent")
"""], cwd=ROOT, capture_output=True,timeout=12)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn(b"independent",p.stdout)

    def test_modern(self):
        meta = {srv.MCP_PREFIX+"protocolVersion":srv.MODERN,
                srv.MCP_PREFIX+"clientCapabilities":{}}
        def call(name, params):
            calls = []
            with patch.object(srv, "_send", calls.append):
                srv._dispatch_request(dict(jsonrpc="2.0",method=name,params=params,id=1),None)
            return calls[0]
        self.assertEqual(call("server/discover",{})["error"]["code"], -32602)
        self.assertEqual(call("server/discover",{"_meta":meta})["result"]["resultType"],"complete")
        self.assertIn("tools",call("tools/list",{"_meta":meta})["result"])
        calls=[]
        with patch.object(srv,"_send",calls.append):
            srv._handle_tool_call(2,dict(_meta=meta,name="doubao_ask",arguments={"question":"test"}))
        res=calls[-1]["result"]
        self.assertEqual(res["structuredContent"]["status"],"running")
        self.assertFalse(res["isError"])
        meta[srv.MCP_PREFIX+"protocolVersion"]="2099-01-01"
        self.assertEqual(call("tools/list",{"_meta":meta})["error"]["code"], -32022)


if __name__ == "__main__":
    unittest.main()
