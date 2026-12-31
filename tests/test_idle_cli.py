"""Idle CLI integration without any live desktop, account or listener."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import idle, instances, server


# Run the normal CLI dispatch and its finally block in a separate interpreter.
_RECORD = """
from unittest.mock import patch
import sys
from doubao_client_mcp import idle, instances, server
sys.argv = ["doubao-client-mcp", "--background-desktop", "--call", "doubao_status"]
with patch.object(idle, "sys", platform="win32"), \
     patch.object(idle, "monotonic", return_value=100.0), \
     patch.object(instances, "verified_identity", return_value=(7, 123)), \
     patch.object(server.usage, "record"), \
     patch.dict(server.DISPATCH, doubao_status=lambda args, cancel: {"ok": True}):
    server.cli()
"""


class IdleCLI(unittest.TestCase):
    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=str(build))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.close = Mock(side_effect=lambda port, owner, *, before_request: before_request())
        self.serve = Mock()
        self.owner = Mock(return_value=(7, 123))
        self.clock = Mock(return_value=159.0)
        for guard in (
                patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name, DOUBAO_MCP_LOCK_DIR=temp.name,
                           DOUBAO_DESKTOP="interactive", DOUBAO_CDP_PORT="9444", DOUBAO_ISOLATED="1"),
                patch.object(idle, "sys", platform="win32"),
                patch.object(idle, "monotonic", self.clock),
                patch.object(idle.win_listener, "identity", self.owner),
                patch.object(instances, "verified_identity", return_value=(7, 123)),
                patch.object(instances, "_target", return_value=("exe", "profile")),
                patch.object(instances, "launch", side_effect=AssertionError("unexpected launch")),
                patch.object(idle.lifecycle, "_close", self.close),
                patch.object(idle.lifecycle, "manage", side_effect=AssertionError("unexpected login")),
                patch.object(server, "serve", self.serve)):
            guard.start()
            self.addCleanup(guard.stop)

    def cli(self, *args, code=0, platform="win32"):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ), patch.object(sys, "argv", ["doubao-client-mcp", *args]), \
                patch.object(sys, "platform", platform), redirect_stdout(out), redirect_stderr(err):
            actual = 0
            try:
                server.cli()
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, (args, out.getvalue(), err.getvalue()))
        return out.getvalue()

    def test_invalid_options_never_probe(self):
        with patch.object(idle, "watch") as watch, patch.object(idle, "release_if_idle") as release:
            for option in ("--idle-seconds", "--release-if-idle"):
                for value in ("0", "-1", "0.5", "bad"):
                    self.cli("--background-desktop", option, value, code=2)
                for env in (dict(DOUBAO_CDP_PORT="9222"), dict(DOUBAO_CDP_PORT="invalid"),
                            dict(DOUBAO_ISOLATED="bad"), dict(DOUBAO_DESKTOP="bad")):
                    with patch.dict(os.environ, DOUBAO_DESKTOP="background"), patch.dict(os.environ, env):
                        self.cli(option, "1", code=2)
                self.cli("--background-desktop", option, "5", "--call", "doubao_status", code=2)
            self.cli("--idle-seconds", "60", code=2)
            self.cli("--background-desktop", "--idle-seconds", "60", platform="linux", code=2)
            self.cli("--idle-seconds", "5", "--release-if-idle", "5", code=2)
            watch.assert_not_called()
            release.assert_not_called()
        self.serve.assert_not_called()
        self.owner.assert_not_called()

    def test_stdio_watch_lifetime(self):
        events = []
        self.serve.side_effect = lambda: events.append("serve")
        with patch.object(idle, "watch") as watch:
            watch.return_value.__enter__.side_effect = lambda: events.append("start")
            watch.return_value.__exit__.side_effect = lambda *args: events.append("stop")
            self.cli("--background-desktop", "--idle-seconds", "120")
            watch.assert_called_once_with(120)
            self.assertEqual(events, ["start", "serve", "stop"])
            self.cli()
            watch.assert_called_with(None)

    def test_activity_from_another_cli_process(self):
        response = subprocess.run([sys.executable, "-B", "-c", _RECORD], cwd=str(ROOT),
                                  capture_output=True, timeout=30, check=True)
        self.assertTrue(json.loads(response.stdout)["ok"])
        with patch.object(instances, "check_update_safe") as update:
            def check():
                return json.loads(self.cli("--release-if-idle", "60"))["status"]

            self.assertEqual(check(), "active")
            self.clock.return_value = 160
            self.assertEqual(check(), "stopped")
            self.assertEqual(check(), "attempted")
            self.close.assert_called_once_with(9444, (7, 123), before_request=ANY)
            update.assert_called_once()
        self.serve.assert_not_called()

    def test_release_unsupported_platform(self):
        with patch.object(idle.sys, "platform", "linux"):
            out = json.loads(self.cli("--release-if-idle", "60", code=1, platform="linux"))
        self.assertFalse(out["ok"])
        self.owner.assert_not_called()
        self.close.assert_not_called()

    def test_release_failure_is_json(self):
        self.owner.side_effect = idle.CDPError("synthetic failure")
        out = json.loads(self.cli("--release-if-idle", "60", code=1))
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])
        self.close.assert_not_called()

    def test_preflight_refusal_reports_no_exit_then_rechecks(self):
        with patch.object(instances, "check_update_safe"):
            self.assertEqual(json.loads(self.cli("--release-if-idle", "60"))["status"], "tracking")
            self.clock.return_value = 220
            request = self.close.side_effect
            self.close.side_effect = idle.CDPError("draft")
            refused = json.loads(self.cli("--release-if-idle", "60", code=1))
            self.assertEqual(refused["status"], "busy")
            self.assertFalse(refused["ok"])
            self.assertFalse(refused["stopped"])
            self.close.side_effect = request
            self.assertTrue(json.loads(self.cli("--release-if-idle", "60"))["stopped"])

    def test_running_profile_allowed_but_upgrades_blocked(self):
        exe = self.root / "install" / "app" / "Doubao.exe"
        profile = self.root / "profiles" / "9444"
        running = dict(exe=str(exe), command="synthetic")
        args = [str(exe), "--user-data-dir=" + str(profile), "--remote-debugging-port=9444"]
        with patch.dict(os.environ, SystemRoot=str(self.root), LOCALAPPDATA=str(self.root)), \
                patch.object(instances.subprocess, "run") as run, \
                patch.object(instances, "_argv", return_value=args), \
                patch.object(instances, "_update_pending", return_value=False) as pending:
            run.return_value.stdout = json.dumps([running]).encode()
            with self.assertRaises(idle.CDPError):
                instances._unused_profile(exe, profile)
            instances.check_update_safe(exe, profile)
            pending.assert_called_once_with(exe, profile)
            pending.return_value = True
            with self.assertRaises(idle.CDPError):
                instances.check_update_safe(exe, profile)
            pending.return_value = False
            for folder in (profile / "update_data", exe.parent.parent):
                updater = dict(updater=str(folder / "update.exe"))
                run.return_value.stdout = json.dumps([running, updater]).encode()
                with self.assertRaises(idle.CDPError):
                    instances.check_update_safe(exe, profile)
            run.side_effect = OSError("no snapshot")
            with self.assertRaises(idle.CDPError):
                instances.check_update_safe(exe, profile)


if __name__ == "__main__":
    unittest.main()
