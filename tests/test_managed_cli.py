"""Managed CLI and stdio dispatch, with only a temporary database and fake desktop."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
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
from doubao_client_mcp import idle, instances, jobs, managed, server, win_listener


class ManagedCLI(unittest.TestCase):
    def guard(self, replacement):
        value = replacement.start()
        self.addCleanup(replacement.stop)
        return value

    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=str(build))
        self.addCleanup(temp.cleanup)
        self.guard(patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name,
                              DOUBAO_MCP_LOCK_DIR=temp.name, DOUBAO_DESKTOP="interactive",
                              DOUBAO_ISOLATED="0"))
        os.environ.pop("DOUBAO_CDP_PORT", None)
        self.guard(patch("socket.socket.connect", side_effect=AssertionError("unexpected connection")))
        self.guard(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))
        self.guard(patch.object(server.usage, "record"))
        self.guard(patch.object(idle, "watch"))
        self.serve = self.guard(patch.object(server, "serve"))
        self.arm = self.guard(patch.object(managed, "arm"))
        self.record = self.guard(patch.object(idle, "record_activity", wraps=idle.record_activity))
        self.identity = self.guard(patch.object(win_listener, "identity", return_value=None))
        self.owner = self.guard(patch.object(instances, "verified_identity", return_value=(7, 123)))
        self.client = self.guard(patch.object(server, "client"))
        self.db = self.client.return_value.__enter__.return_value
        self.db.list_models.return_value = ["test"]
        self.db.current_model.return_value = "test"
        self.status = self.guard(patch.object(server, "tool_doubao_status", side_effect=lambda: dict(
            port=server.port_number(), logged_in=True, usable=True, desktop_verified=True)))
        self.launch = self.guard(patch.object(instances, "launch", side_effect=lambda port, **kw: dict(
            ok=True, pid=7, port=port, isolated=True, desktop_verified=True)))

    def cli(self, *args, code=0, platform="win32", managed_mode=True, stderr=None):
        flags = ["--managed-background"] if managed_mode else []
        out, err = io.StringIO(), stderr if stderr is not None else io.StringIO()
        with patch.dict(os.environ), patch.object(sys, "argv", ["doubao-client-mcp", *flags, *args]), \
                patch.object(sys, "platform", platform), redirect_stdout(out), redirect_stderr(err):
            actual = 0
            try:
                server.cli()
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, (args, out.getvalue(), err.getvalue()))
        return out.getvalue()

    def test_cold_ask_waits_and_dispatches_once_under_one_lock(self):
        events = []

        @contextmanager
        def lock(port, cancel=None):
            events.append(("lock", port, instances.background_desktop()))
            try:
                yield
            finally:
                events.append("unlock")

        def start(port=None, isolated=None, cancel=None, wait_ready=0):
            events.append(("start", wait_ready))
            return dict(ok=True, usable=True, status="ready", port=port, pid=7,
                        desktop_verified=True, isolated=True)

        def ask(args, cancel):
            events.append(("ask", args["question"]))
            return dict(ok=True)

        with patch.object(server, "window_lock", lock), patch.object(server, "tool_doubao_launch", start), \
                patch.dict(server.DISPATCH, doubao_ask=ask):
            self.cli("--call", "doubao_ask", "--args", '{"question":"test"}')
        self.assertEqual(events, [("lock", 9444, True), ("start", 120), ("ask", "test"), "unlock"])
        self.record.assert_called_once_with(9444, expected_owner=(7, 123))
        self.arm.assert_called_once_with(1800, 9444)

    def test_warm_models_custom_port_and_timer(self):
        os.environ["DOUBAO_CDP_PORT"] = "9543"
        self.identity.return_value = (7, 123)
        out = json.loads(self.cli("--idle-seconds", "37", "--call", "doubao_models"))
        self.assertEqual(out["models"], ["test"])
        self.launch.assert_not_called()
        self.arm.assert_called_once_with(37, 9543)

    def test_unreadable_listener_is_not_a_free_port(self):
        self.identity.side_effect = OSError("synthetic probe failure")
        self.cli("--call", "doubao_models", code=1)
        self.launch.assert_not_called()
        self.client.assert_not_called()
        self.record.assert_not_called()
        self.arm.assert_not_called()

    def test_replacement_before_dispatch_or_after_answer_never_inherits_activity(self):
        self.identity.return_value = (7, 122)
        self.cli("--call", "doubao_models", code=1)
        self.client.assert_not_called()
        self.record.assert_not_called()
        self.identity.return_value = (7, 123)
        self.owner.side_effect = [(7, 123), (7, 124)]
        out = json.loads(self.cli("--call", "doubao_models"))
        self.assertEqual(out["models"], ["test"])
        self.record.assert_called_once_with(9444, expected_owner=(7, 123))
        self.arm.assert_not_called()

    def test_verified_cold_timeout_is_tracked_without_sending(self):
        timeout = dict(ok=False, status="not_ready", port=9444, started=True, pid=7,
                       desktop_verified=True, isolated=True)
        with patch.object(server, "tool_doubao_launch", return_value=timeout):
            self.cli("--call", "doubao_models", code=1)
        self.client.assert_not_called()
        self.arm.assert_called_once_with(1800, 9444)

    def test_failed_start_does_not_submit(self):
        self.launch.side_effect = None
        self.launch.return_value = dict(ok=False, error="busy")
        with patch.object(server, "tool_doubao_ask") as ask:
            out = json.loads(self.cli("--call", "doubao_ask", "--args", '{"question":"test"}', code=1))
        self.assertFalse(out["ok"])
        ask.assert_not_called()
        self.launch.assert_called_once()
        self.record.assert_not_called()
        self.arm.assert_not_called()

    def test_explicit_launch_waits_only_when_requested_or_cold(self):
        for listener, args, waits in ((None, {}, True), (None, {"wait_ready": 0}, False),
                                      ((7, 123), {}, False), ((7, 123), {"wait_ready": 9}, True)):
            with self.subTest(listener=listener, args=args):
                self.identity.return_value = listener
                self.launch.reset_mock()
                self.status.reset_mock()
                self.cli("--call", "doubao_launch", "--args", json.dumps(args))
                self.launch.assert_called_once()
                self.assertEqual(self.status.call_count, int(waits))

    def test_slow_cold_start_waits_for_input_but_explicit_timeout_wins(self):
        for args, code in (({}, 0), ({"wait_ready": 60}, 1)):
            with self.subTest(args=args), patch.object(server.time, "monotonic", return_value=0.) as clock, \
                    patch.object(server.time, "sleep"):
                def status():
                    if not clock.return_value:
                        clock.return_value = 73.
                        return dict(port=9444, loading=True, usable=False)
                    return dict(port=9444, logged_in=True, usable=True, desktop_verified=True)
                self.status.side_effect = status
                out = json.loads(self.cli("--call", "doubao_launch", "--args", json.dumps(args), code=code))
                self.assertEqual(out["status"], "not_ready" if code else "ready")
        self.assertEqual(self.launch.call_count, 2)

    def test_managed_ensure_and_queue_respect_caller_budget(self):
        with patch.object(server, "_invoke", return_value={"ok": True}) as dispatch:
            self.cli("--ensure-background")
            dispatch.assert_called_once_with("doubao_launch", {"wait_ready": 120})
        runner = server.queueing.Runner(server, 300, None)
        timeout = dict(ok=False, status="not_ready", port=9444, started=True, pid=7,
                       desktop_verified=True, isolated=True)
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), managed.session(1800), \
                patch.object(idle, "sys", platform="win32"), \
                patch.object(server, "tool_doubao_launch", return_value=timeout) as launch:
            for budget, expected in ((300, 120), (9, 9)):
                with patch.object(runner, "budget", return_value=budget), server._window(9444) as bind:
                    self.assertEqual(runner._ready(True, bind)["status"], "not_ready")
                launch.assert_called_with(9444, True, None, expected)
        self.assertEqual(self.arm.call_count, 2)
        self.client.assert_not_called()

    def test_ensure_arms_only_after_successful_activity_record(self):
        self.cli("--ensure-background", "--idle-seconds", "19")
        self.arm.assert_called_once_with(19, 9444)
        self.arm.reset_mock()
        self.record.return_value = False
        self.cli("--ensure-background")
        self.arm.assert_not_called()

    def test_activity_write_failure_preserves_answer(self):
        self.identity.return_value = (7, 123)
        with patch.object(idle, "_activity", side_effect=OSError("disk full")), \
                patch.object(server, "tool_doubao_ask", return_value=dict(ok=True, answer="saved")) as ask:
            out = json.loads(self.cli("--call", "doubao_ask", "--args", '{"question":"test"}'))
        self.assertEqual(out["answer"], "saved")
        ask.assert_called_once()
        self.arm.assert_not_called()

    def test_watcher_and_log_failure_preserve_answer(self):
        self.identity.return_value = (7, 123)
        self.arm.side_effect = OSError("watcher unavailable")
        err = io.StringIO()
        with patch.object(err, "write", side_effect=OSError("broken stderr")), \
                patch.object(server, "tool_doubao_ask", return_value=dict(ok=True, answer="saved")) as ask:
            out = json.loads(self.cli("--call", "doubao_ask", "--args", '{"question":"test"}', stderr=err))
        self.assertEqual(out["answer"], "saved")
        ask.assert_called_once()
        self.arm.assert_called_once_with(1800, 9444)

    def test_stdio_uses_managed_dispatch(self):
        self.serve.side_effect = lambda: server._handle_tool_call(1, {"name": "doubao_models"})
        reply = json.loads(self.cli())
        self.assertFalse(reply["result"]["isError"])
        self.launch.assert_called_once()
        self.db.list_models.assert_called_once()
        self.arm.assert_called_once_with(1800, 9444)

    def test_diagnostics_metadata_cache_and_rejected_calls_stay_idle(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"):
            job, _ = jobs.reserve({})
            job.update({}, dict(ok=True, status="done"))
        self.cli("--version")
        self.cli("--list-tools")
        for name in ("doubao_doctor", "doubao_status", "doubao_cloud_cache_clear", "doubao_tasks"):
            self.cli("--call", name)
        for name, action in (("doubao_task", "get"), ("doubao_task", "refresh"),
                             ("doubao_wait", None), ("doubao_task", "forget")):
            args = dict(task_id=job.id)
            if action:
                args["action"] = action
            self.cli("--call", name, "--args", json.dumps(args))
        self.cli("--call", "unknown", code=1)
        self.cli("--call", "doubao_ask", "--args", "{}", code=1)
        self.cli("--call", "doubao_launch", "--args", '{"port":9222}', code=1)
        self.launch.assert_not_called()
        self.record.assert_not_called()
        self.arm.assert_not_called()

    def test_local_choose_and_unconfirmed_task_actions_never_wake_or_rearm(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"):
            complete, _ = jobs.reserve({})
            complete.update({}, dict(ok=True, status="done"))
            interrupted, _ = jobs.reserve({})
        self.cli("--call", "doubao_choose", "--args", json.dumps(dict(task_id=complete.id, choice="x")))
        for name, extra in (("doubao_wait", {}), ("doubao_choose", {"choice": "x"}),
                            ("doubao_task", {"action": "refresh"}), ("doubao_task", {"action": "cancel"})):
            out = json.loads(self.cli("--call", name, "--args",
                                      json.dumps(dict(task_id=interrupted.id, **extra)), code=1))
            self.assertEqual(out["status"], "send_unknown")
        self.launch.assert_not_called()
        self.record.assert_not_called()
        self.client.assert_not_called()

    def test_resume_binds_only_when_ready_and_verified(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"):
            job, _ = jobs.reserve({})
            job.update(dict(confirmed=True, conversation_id="test"))
        args = json.dumps(dict(task_id=job.id))
        with patch.object(server, "tool_doubao_task", return_value=dict(ok=True, status="done")) as poll:
            self.cli("--call", "doubao_resume", "--args", args)
            self.record.assert_called_once_with(9444, expected_owner=(7, 123))
            self.record.reset_mock()
            self.identity.return_value = (7, 124)
            self.cli("--call", "doubao_resume", "--args", args, code=1)
            self.record.assert_not_called()
            poll.assert_called_once()

    def test_replayed_request_reuses_finished_receipt_without_waking(self):
        args = dict(question="test", request_id="same-key")

        def finish(*unused, job):
            return job.update({}, dict(ok=True, status="done", answer="stored"))

        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), patch.object(server, "_turn", finish):
            receipt = server.DISPATCH["doubao_ask"](args)
        out = json.loads(self.cli("--call", "doubao_ask", "--args", json.dumps(args)))
        self.assertEqual(out, receipt)
        self.assertEqual(out["answer"], "stored")
        self.client.assert_not_called()
        self.launch.assert_not_called()
        self.arm.assert_not_called()

    def test_invalid_configuration_rejected_before_probing(self):
        for value in ("0", "-1", "0.5", "bad"):
            self.cli("--idle-seconds", value, "--call", "doubao_models", code=2)
        self.cli("--call", "doubao_models", platform="linux", code=2)
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9222"):
            self.cli("--call", "doubao_models", code=2)
        self.identity.assert_not_called()
        self.launch.assert_not_called()
        self.client.assert_not_called()
        self.arm.assert_not_called()

    def test_plain_background_retains_manual_start_and_stdio_only_timer(self):
        self.cli("--background-desktop", "--call", "doubao_models", managed_mode=False)
        self.db.list_models.assert_called_once()
        self.launch.assert_not_called()
        self.cli("--background-desktop", "--idle-seconds", "5", "--call", "doubao_models",
                 managed_mode=False, code=2)
        self.arm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
