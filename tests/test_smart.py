"""CLI, stdio, real queue storage and synthetic sends for smart dispatch."""
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import jobs, queue_store, queueing, runtime, server as api
from doubao_client_mcp.cdp_client import CancelledError, SendUnknown
if __package__:
    from .test_reviews import Desktop
    from .workflow_fixtures import disposable_db
else:
    from test_reviews import Desktop
    from workflow_fixtures import disposable_db

TOOL = "doubao_smart"


class SmartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "private"
        self.db = Desktop()
        self.args = dict(question="用一句话解释彩虹", request_id="example", action="run")
        for guard in (
            disposable_db(temp.name),
            patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=str(self.root), DOUBAO_MCP_LOCK_DIR=str(self.root),
                       DOUBAO_CDP_PORT="47770", DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1"),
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

    def call(self, **args):
        params = dict(name=TOOL, arguments=args, _meta={api.MCP_PREFIX + "protocolVersion": api.MODERN})
        with patch.object(api, "_send") as send:
            api._handle_tool_call(10, params)
        send.assert_called_once()
        reply = send.call_args[0][0]["result"]
        out = reply["structuredContent"]
        self.assertEqual(out, json.loads(reply["content"][0]["text"]))
        self.assertEqual(reply["isError"], not out["ok"])
        return out

    def test_preview_does_not_touch_windows_files_or_usage(self):
        args = dict(question="private question", files=["D:/private.pdf"])
        first = self.call(**args)
        self.assertTrue(api._cached_call(dict(name=TOOL, arguments=args)))
        self.assertFalse(api._cached_call(dict(name=TOOL, arguments=self.args)))
        self.assertEqual(first["status"], "preview")
        self.assertEqual(first["plan"]["intent"], "files")
        self.assertEqual(first["plan"]["upload_count"], 1)
        self.assertNotIn("private", json.dumps(first))
        for incoming in (args, []):
            with patch.object(sys, "argv", ["cli", "--call", TOOL, "--args", json.dumps(incoming)]), \
                    redirect_stdout(io.StringIO()) as out:
                if isinstance(incoming, list):
                    with self.assertRaises(SystemExit):
                        api.cli()
                    self.assertFalse(json.loads(out.getvalue())["ok"])
                else:
                    api.cli()
                    self.assertEqual(json.loads(out.getvalue()), first)
        api.tool_doubao_launch.assert_not_called()
        api.usage.record.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_refuses_incomplete_plans_before_window_or_lease(self):
        for change in [
            dict(question="生成一张海报"), dict(question="生成一段视频"), dict(question="联网查资料"),
            dict(question="在云电脑运行脚本"), dict(question="总结附件"), dict(model=" "),
            dict(models=["Alpha", "Beta"], max_calls=2), dict(models=["Alpha", "Alpha"]),
            dict(max_calls=True), dict(max_calls=0), dict(files=["relative.pdf"]),
            dict(model="Alpha", strategy="code"), dict(intent="cloud", strategy="auto"),
            dict(intent="chat", models=["Alpha", "Beta"]), dict(intent="panel", model="Alpha"),
            dict(intent="research", files=["D:/file.pdf"]), dict(intent="chat", network="prompt"),
            dict(allow=["invalid"]), dict(allow=["web", "web"]), dict(request_id=""), dict(timeout=0),
            dict(intent="panel", synthesize=False, synthesis_model="Alpha"), dict(permission="all"),
            dict(env="local"), dict(mode="work", intent="image"), dict(intent="cloud", mode="chat"),
            dict(intent="cloud", env="local"), dict(mode="work", intent="panel", max_calls=3)
        ]:
            with self.subTest(change=change):
                self.assertFalse(self.call(**dict(self.args, **change))["ok"])
        self.assertFalse(self.call(question="hi", action="run")["ok"])
        self.assertFalse(self.root.exists())
        self.assertEqual(self.db.attempts, [])
        api.tool_doubao_launch.assert_not_called()

    def test_one_queue_across_intents(self):
        first = self.call(**self.args)
        self.assertTrue(first["ok"])
        self.assertEqual(first["results"][0]["answer"], "观点甲")
        self.assertEqual(self.db.sends[0]["strategy"], "fast")
        self.assertEqual(first["request_id"], "example")
        self.assertEqual(first["queue_request_id"], "smart/example")
        self.assertEqual(self.call(**dict(self.args, timeout=180)), first)
        for changed in (dict(intent="code"), dict(intent="cloud"), dict(question="changed"),
                        dict(intent="panel", models=["Alpha", "Beta"], max_calls=3)):
            self.assertFalse(self.call(**dict(self.args, **changed))["ok"])
        self.assertEqual(len(self.db.sends), 1)
        self.assertEqual(len(queue_store.listing()["queues"]), 1)
        self.assertEqual(api.tool_doubao_launch.call_count, 1)
        self.assertEqual(jobs.get(first["results"][0]["task_id"]).view()["answer"], "观点甲")

    def test_budget_counts_synthesis_and_reuse(self):
        preview = self.call(question="请两个模型独立评估")
        self.assertEqual(preview["plan"]["models"], ["快速", "专家"])
        self.assertFalse(preview["plan"]["runnable"])
        args = dict(self.args, models=["Alpha", "Beta"], synthesis_model="Gamma")
        self.assertEqual(self.call(**dict(args, max_calls=2))["status"], "not_dispatched")
        self.assertEqual(len(self.db.attempts), 0)
        full = dict(args, max_calls=3)
        row = self.call(**full)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["synthesis"]["answer"], "汇总")
        self.assertEqual(row["plan"]["estimated_calls"], 3)
        self.assertEqual(self.call(**full), row)
        self.assertFalse(self.call(**dict(full, intent="cloud", models=["Beta", "Alpha"]))["ok"])
        self.assertFalse(self.call(**dict(self.args, intent="cloud"))["ok"])
        self.assertEqual([s["preferred"] for s in self.db.sends], [["Alpha"], ["Beta"], ["Gamma"]])
        self.assertEqual(self.db.sends[0]["verify_models"], ["Alpha", "Beta", "Gamma"])
        self.assertNotIn("verify_models", self.db.sends[1])
        self.assertNotIn("verify_models", self.db.sends[2])

    def test_work_review_must_be_explicit_and_is_bound_to_the_receipt(self):
        args = dict(self.args, mode="work", env="cloud", models=["Alpha", "Beta"],
                    synthesis_model="Gamma", max_calls=3)
        out = self.call(**args)
        self.assertEqual(out["status"], "done")
        self.assertEqual((out["plan"]["mode"], out["plan"]["env"]), ("work", "cloud"))
        self.assertEqual(self.db.sends[0]["verify_models"], ["Alpha", "Beta"])
        for sent in self.db.sends[:2]:
            self.assertEqual((sent["mode"], sent["env"]), ("work", "cloud"))
        self.assertEqual(self.db.sends[2]["mode"], "chat")
        self.assertIsNone(self.db.sends[2]["env"])
        self.assertEqual(self.call(**args), out)
        self.assertFalse(self.call(**dict(args, env="local"))["ok"])
        self.assertEqual(len(self.db.sends), 3)

    def test_implicit_routing_reports_fallback_and_cannot_override_explicit_strategy(self):
        args = dict(self.args, question="请推导公式")
        original = self.db.ask

        def ask(question, **kwargs):
            self.assertTrue(kwargs["allow_fast_fallback"])
            self.db.turn_context["routing"] = dict(strategy="reasoning", resolved_strategy="fast",
                                                  fallback=True, reason="只有快速可用")
            return original(question, **kwargs)

        with patch.object(self.db, "ask", side_effect=ask):
            result = self.call(**args)
        self.assertEqual(result["warning"], "只有快速可用")
        self.assertEqual(self.call(**args), result)
        self.assertFalse(self.call(**dict(args, strategy="reasoning"))["ok"])
        self.assertEqual(len(self.db.sends), 1)
        for params in (dict(intent="reasoning"), dict(strategy="reasoning"), dict(model="Alpha"), dict(mode="work")):
            explicit = self.call(question=args["question"], **params)
            self.assertFalse(explicit["plan"]["allow_fast_fallback"])
        for name in ("allow_fast_fallback", "verify_models"):
            with self.assertRaises(ValueError):
                api._validate_args("doubao_ask", dict(question="test", **{name: True}))

    def test_cloud_with_files_and_full_model_name(self):
        args = dict(self.args, question="用云电脑运行脚本", allow=["cloud"],
                    files=["D:/example.txt"], model="Alpha")
        reply = self.call(**args)
        self.assertEqual(reply["status"], "done")
        self.assertEqual(reply["plan"]["intent"], "cloud")
        sent, = self.db.sends
        self.assertEqual((sent["env"], sent["mode"]), ("cloud", "work"))
        self.assertEqual(sent["preferred"], ["Alpha"])
        self.assertEqual(sent["files"], args["files"])
        self.assertEqual(self.call(**args), reply)
        self.assertEqual(len(self.db.sends), 1)

    def test_skill_selection_does_not_implicitly_request_work(self):
        for intent, permission, skill in [("生成图片", "image", "图片生成"), ("做一段短视频", "video", "视频生成")]:
            out = self.call(**dict(self.args, question=intent, allow=[permission], request_id=permission))
            self.assertEqual(out["status"], "done")
            self.assertEqual(self.db.sends[-1]["skill"], skill)
            self.assertEqual(self.db.sends[-1]["mode"], "chat")
        out = self.call(**dict(self.args, intent="files", files=["D:/sample.txt"], model="Alpha"))
        self.assertEqual(out["status"], "done")
        self.assertEqual(self.db.sends[-1]["files"], ["D:/sample.txt"])
        self.assertEqual(self.db.sends[-1]["preferred"], ["Alpha"])

    def test_web_does_not_silently_relax_switch_verification(self):
        for network in ("verified", "prompt"):
            out = self.call(**dict(self.args, question="查一下最新新闻", allow=["web"],
                                   request_id=network, network=network))
            self.assertEqual(out["status"], "done")
            if network == "verified":
                self.assertTrue(self.db.sends[-1]["web_search"])
            else:
                self.assertNotIn("web_search", self.db.sends[-1])
                self.assertIn("请联网", self.db.sends[-1]["question"])

    def test_research_reuses_receipts_even_without_sources(self):
        args = dict(self.args, question="请多路调研并交叉核实来源", allow=["web"], max_calls=2, synthesize=False)
        out = self.call(**args)
        self.assertEqual(out["status"], "insufficient_sources")
        self.assertEqual(out["plan"]["estimated_calls"], 2)
        self.assertFalse(out["ok"])
        self.assertEqual(self.call(**args), out)
        self.assertEqual(len(self.db.sends), 2)
        self.assertTrue(all(row["web_search"] for row in self.db.sends))

    def test_pending_then_resume(self):
        row = self.call(**dict(self.args, timeout=1))
        self.assertEqual(row["status"], "running")
        self.assertEqual(self.call(**self.args)["status"], "done")
        self.assertEqual(len(self.db.sends), 1)

    def test_do_not_retry_unknown_delivery(self):
        self.db.failure = SendUnknown("unknown")
        first = self.call(**self.args)
        self.assertEqual(first["status"], "send_unknown")
        self.assertEqual(self.call(**self.args), first)
        self.assertEqual(len(self.db.attempts), 1)

    def test_combined_requests_keep_permissions_and_missing_attachments(self):
        for changes in [
            dict(question="根据附件联网查资料", allow=["web"]),
            dict(question="在云电脑运行附件中的脚本", allow=["cloud"]),
            dict(question="请联网检索并生成海报", allow=["image", "web"]),
            dict(question="生成图片和视频", allow=["image", "video"]),
            dict(question="请三个模型分别回答", max_calls=4),
            dict(question="请让12个模型分别评审", max_calls=13),
            dict(question="请让两个模型联网查资料", max_calls=3),
            dict(question="联网查资料", models=["Alpha", "Beta"], max_calls=3),
        ]:
            with self.subTest(changes=changes):
                item = self.call(**dict(self.args, **changes))
                self.assertEqual(item["status"], "not_dispatched")
        self.assertEqual(item["plan"]["intent"], "research")
        self.assertEqual(item["plan"]["missing_permissions"], ["web"])
        self.assertEqual(self.call(question="请让1个模型回答")["plan"]["intent"], "chat")
        self.assertEqual(self.call(question="把“生成视频”翻译成英文")["plan"]["intent"], "chat")
        with patch.object(api.smart.os, "name", "nt"):
            with self.assertRaises(api._InputError):
                api.smart._prepare(dict(question="附件", files=["/tmp/a.txt"]), api)
        api.tool_doubao_launch.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_timeout_in_lease_and_queue_registration(self):
        @contextmanager
        def waiting(check):
            self.db.clock += 2
            yield

        original = queue_store.open_queue

        def slow(*a, **kw):
            self.db.clock += 2
            return original(*a, **kw)

        for i, options in enumerate((dict(), dict(intent="cloud"),
                                    dict(intent="panel", models=["Alpha", "Beta"], max_calls=3))):
            args = dict(self.args, timeout=1, request_id=str(i), **options)
            with patch.object(api.idle, "lease", waiting):
                self.assertEqual(self.call(**args)["status"], "pending")
            with patch.object(queue_store, "open_queue", slow):
                self.assertEqual(self.call(**args)["status"], "pending")
        self.assertFalse(self.db.attempts)
        api.tool_doubao_launch.assert_not_called()

    def test_cancel_aborts_before_dispatch(self):
        with self.assertRaises(CancelledError):
            api._invoke(TOOL, self.args, lambda: True)
        self.assertFalse(self.db.attempts)


if __name__ == "__main__":
    unittest.main()
