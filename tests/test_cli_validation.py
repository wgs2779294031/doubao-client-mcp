"""Offline CLI and JSON-RPC boundaries. Never dispatch a real desktop operation."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import __version__, server as srv
from doubao_client_mcp.validation import validate


PRIVATE = "synthetic-private-token"
QUESTION = {"question": "请保留原文 💡\n  第二行\n\n" + PRIVATE, "timeout": 0, "background": False}
INVALID = [
    ("doubao_ask", {}, "arguments.question"),
    ("doubao_ask", {"question": " \r\n\t", "model": PRIVATE}, "arguments.question"),
    ("doubao_ask", {"question": False}, "arguments.question"),
    ("doubao_ask", dict(QUESTION, timeout=True), "arguments.timeout"),
    ("doubao_ask", dict(QUESTION, timeout=-1), "arguments.timeout"),
    ("doubao_ask", dict(QUESTION, background=1), "arguments.background"),
    ("doubao_ask", dict(QUESTION, restore="false"), "arguments.restore"),
    ("doubao_ask", dict(QUESTION, mode=PRIVATE), "arguments.mode"),
    ("doubao_ask", dict(QUESTION, files=PRIVATE), "arguments.files"),
    ("doubao_ask", dict(QUESTION, files=[PRIVATE, " "]), "arguments.files[1]"),
    ("doubao_ask", dict(QUESTION, **{PRIVATE: True}), "arguments"),
    ("doubao_ask_file", {"question": PRIVATE, "path": "\n"}, "arguments.path"),
    ("doubao_launch", {"port": 0}, "arguments.port"),
    ("doubao_launch", {"port": 65536}, "arguments.port"),
    ("doubao_launch", {"port": 1.5}, "arguments.port"),
    ("doubao_usage", {"days": 3661}, "arguments.days"),
    ("doubao_cloud_cache_clear", {"older_than_days": True}, "arguments.older_than_days"),
    ("doubao_cloud_get", {"paths": []}, "arguments.paths"),
    ("doubao_cloud_get", {"paths": [PRIVATE] * 9}, "arguments.paths"),
    ("doubao_compare", {"question": PRIVATE, "models": ["x", "x"]}, "arguments.models"),
    ("doubao_batch", {"tasks": [QUESTION, []]}, "arguments.tasks[1]"),
    ("doubao_batch", {"tasks": [QUESTION, {}]}, "arguments.tasks[1].question"),
    ("doubao_batch", {"tasks": [dict(QUESTION, **{PRIVATE: True})]}, "arguments.tasks[0]"),
    ("doubao_batch", {"tasks": [dict(QUESTION, files=[None])]}, "arguments.tasks[0].files[0]"),
]


class SchemaTests(unittest.TestCase):
    def test_reject_invalid_without_echo(self):
        for name, args, field in INVALID:
            with self.subTest(name=name, field=field), self.assertRaises(ValueError) as caught:
                validate(args, srv.INPUT_SCHEMAS[name])
            self.assertIn(field, str(caught.exception))
            self.assertNotIn(PRIVATE, str(caught.exception))

    def test_bounds_and_numbers(self):
        for port in (1, 65535):
            validate({"port": port}, srv.INPUT_SCHEMAS["doubao_launch"])
        for value in (0, 0.5, 2):
            validate(value, {"type": "number", "minimum": 0, "maximum": 2})
        for value in (False, "1", float("nan"), float("-inf"), float("inf"), -1, 2.01):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate(value, {"type": "number", "minimum": 0, "maximum": 2})
        validate({"tasks": [QUESTION]}, srv.INPUT_SCHEMAS["doubao_batch"])


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.invoke = Mock(return_value={"ok": True})
        self.record = Mock()
        self.serve = Mock()
        for guard in (patch.object(srv, "_invoke", self.invoke),
                      patch.object(srv.usage, "record", self.record),
                      patch.object(srv, "serve", self.serve),
                      patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0",
                                 DOUBAO_MCP_SCREENSHOTS="0")):
            guard.start()
            self.addCleanup(guard.stop)

    def cli(self, *argv, stdin="", code=0, module=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["doubao-client-mcp", *argv]), \
                patch.object(sys, "stdin", io.StringIO(stdin)), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            actual = 0
            try:
                if module:
                    runpy.run_module("doubao_client_mcp", run_name="__main__")
                else:
                    srv.cli()
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code)
        self.assertNotIn(PRIVATE, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue()

    def rpc(self, params, method="tools/call"):
        # Exercise dispatch, worker cleanup and real JSON serialization synchronously.
        pool = Mock()
        pool.submit.side_effect = lambda fn, *args: fn(*args)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            srv._dispatch_request({"id": "offline", "jsonrpc": "2.0",
                                   "method": method, "params": params}, pool)
        self.assertNotIn(PRIVATE, stdout.getvalue() + stderr.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["id"], "offline")
        self.assertNotIn("offline", srv._INFLIGHT)
        return result

    def test_ensure_background_is_one_call_in_the_correct_mode(self):
        self.cli("--ensure-background")
        self.invoke.assert_called_once_with("doubao_launch", {"wait_ready": 60})
        self.assertEqual(os.environ["DOUBAO_DESKTOP"], "background")
        self.cli("--ensure-background", "--login", code=2)
        self.invoke.assert_called_once()

    def test_module_version_and_tools(self):
        self.assertEqual(self.cli("--version", module=True).strip(), __version__)
        tools = json.loads(self.cli("--list-tools", module=True))
        self.assertEqual(tools, srv.TOOLS)
        self.assertEqual({t["name"] for t in tools}, set(srv.DISPATCH))
        self.assertTrue(all(not t["inputSchema"]["additionalProperties"] for t in tools))
        self.assertEqual(self.cli(module=True), "")
        self.serve.assert_called_once()
        self.invoke.assert_not_called()
        self.record.assert_not_called()

    def test_utf8_stdin_file_and_inline(self):
        raw = json.dumps(QUESTION, ensure_ascii=False)
        for opts, stdin in [(("--args", "-"), "\ufeff" + raw), (("--args", raw), "")]:
            self.assertTrue(json.loads(self.cli("--call", "doubao_ask", *opts, stdin=stdin))["ok"])
            self.invoke.assert_called_once_with("doubao_ask", QUESTION)
            self.invoke.reset_mock()

        def reader(path, encoding):
            self.assertEqual(path, PRIVATE)
            return io.TextIOWrapper(io.BytesIO(("\ufeff" + raw).encode()), encoding=encoding)

        with patch("builtins.open", side_effect=reader):
            self.cli("--call", "doubao_ask", "--args-file", PRIVATE)
        self.invoke.assert_called_once_with("doubao_ask", QUESTION)

    def test_bad_file_syntax_and_empty_options(self):
        with patch("builtins.open", side_effect=FileNotFoundError(PRIVATE)):
            result = self.cli("--call", "doubao_tasks", "--args-file", PRIVATE, code=1)
            self.assertIn("UTF-8", json.loads(result)["error"])
        for opts in [("--call", ""), ("--call", PRIVATE),
                     ("--call", "doubao_tasks", "--args-file", ""),
                     ("--call", "doubao_tasks", "--args", '{"' + PRIVATE + '":'),
                     ("--call", "doubao_tasks", "--args", "[]")]:
            self.assertFalse(json.loads(self.cli(*opts, code=1))["ok"])
        for opts in [("--args", PRIVATE), ("--call", "doubao_tasks", "--argsx", PRIVATE),
                     ("--call", "doubao_tasks", "--args", PRIVATE, "--args-file", PRIVATE)]:
            self.cli(*opts, code=2)
        self.invoke.assert_not_called()
        self.serve.assert_not_called()

    def test_invalid_invocations_are_never_dispatched(self):
        meta = {srv.MCP_PREFIX + "protocolVersion": srv.MODERN,
                srv.MCP_PREFIX + "clientCapabilities": {}}
        for name, args, field in INVALID:
            with self.subTest(name=name, field=field):
                raw = self.cli("--call", name, "--args", json.dumps(args), code=1)
                self.assertIn(field, json.loads(raw)["error"])
                for attrs in ({}, meta):
                    reply = self.rpc({"name": name, "arguments": args, "_meta": attrs})["result"]
                    self.assertTrue(reply["isError"])
                    out = json.loads(reply["content"][0]["text"])
                    self.assertIn(field, out["error"])
                    if attrs:
                        self.assertEqual(reply["structuredContent"], out)
        self.assertNotIn(PRIVATE, str(self.record.call_args_list))
        self.invoke.assert_not_called()

    def test_invalid_rpc_envelopes_and_handshake(self):
        for bad in (True, 42, [PRIVATE], {PRIVATE: 1}):
            response = self.rpc({"protocolVersion": bad}, method="initialize")
            self.assertEqual(response["error"]["code"], -32602)
        for version in (PRIVATE, "2099-01-01"):
            meta = {srv.MCP_PREFIX + "protocolVersion": version,
                    srv.MCP_PREFIX + "clientCapabilities": {}}
            error = self.rpc({"_meta": meta}, "tools/list")["error"]
            self.assertEqual(error["code"], -32022)
            self.assertEqual("requested" in error["data"], version != PRIVATE)
        self.assertEqual(self.rpc({}, "ping")["result"], {})
        for params in ([], {"name": [PRIVATE]}, {"name": "doubao_tasks", "arguments": [PRIVATE]},
                       {"name": "doubao_tasks", "_meta": PRIVATE}):
            self.assertEqual(self.rpc(params)["error"]["code"], -32602)
        self.assertTrue(self.rpc({"name": PRIVATE})["result"]["isError"])
        self.invoke.assert_not_called()

    def test_unexpected_errors_private_business_errors_actionable(self):
        for exc in (OSError(PRIVATE), RuntimeError(PRIVATE), ValueError(PRIVATE),
                    srv.CDPError("缺少可用输入框")):
            self.invoke.side_effect = exc
            cli = json.loads(self.cli("--call", "doubao_tasks", code=1))
            rpc = self.rpc({"name": "doubao_tasks"})["result"]
            self.assertTrue(rpc["isError"])
            self.assertFalse(cli["ok"])
            if isinstance(exc, srv.CDPError):
                self.assertIn(str(exc), cli["error"])
                self.assertIn(str(exc), rpc["content"][0]["text"])

    def test_nested_tool_errors_and_paths(self):
        self.invoke.side_effect = RuntimeError(PRIVATE)
        with patch.object(srv, "client", side_effect=RuntimeError(PRIVATE)), \
                patch.object(srv, "_hint", return_value="hint"):
            for result in (srv.tool_doubao_models(), srv._pending(RuntimeError(PRIVATE)),
                           srv._batch({"tasks": [QUESTION]}, None),
                           srv._collect({"task_ids": ["test"]}, None)):
                self.assertFalse(result["ok"])
                self.assertNotIn(PRIVATE, str(result))
        for exists in (True, False):
            with patch.object(os.path, "exists", return_value=exists), \
                    patch.object(srv, "tool_doubao_ask", return_value={"ok": False}):
                result = srv.tool_doubao_ask_file("test", PRIVATE)
                self.assertNotIn(PRIVATE, str(result))
        expected = "当前实例找不到这个任务号"
        self.assertEqual(srv._error_text(ValueError(expected)), expected)

    def test_doctor_masks_status_and_probe_errors(self):
        self.invoke.side_effect = lambda name, args, cancel=None: srv._doctor(args, cancel)
        with patch.object(srv, "tool_doubao_status", side_effect=[
                {"account": PRIVATE, "error": PRIVATE, "health": {"dialog": {"text": PRIVATE}}},
                RuntimeError(PRIVATE)]):
            report = json.loads(self.cli("--call", "doubao_doctor"))["report"]
            self.assertTrue(report["health"]["dialog_visible"])
            reply = self.rpc({"name": "doubao_doctor"})["result"]
            self.assertTrue(json.loads(reply["content"][0]["text"])["report"]["status"]["probe_error"])


if __name__ == "__main__":
    unittest.main()
