"""Offline instance selection and startup checks. Never open a real client."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import instances as ins


class Instances(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.exe = self.root / "模拟 客户端.exe"
        self.exe.touch()
        self.profile = self.root / "profiles" / "9333"
        self.flags = ["--remote-debugging-port=9333", f"--user-data-dir={self.profile}"]
        self.owner = (17, self.exe, self.flags)
        self.listener = Mock(return_value=None)
        self.ready = Mock(return_value=True)
        self.spawn = Mock()
        for guard in [
            patch.dict(os.environ, DOUBAO_CDP_PORT="9333", DOUBAO_MCP_STATE_DIR=str(self.root)),
            patch.object(ins.sys, "platform", "win32"),
            patch.object(ins, "CLIENT_EXE", str(self.exe)),
            patch.object(ins, "_listener", self.listener),
            patch.object(ins, "_ready", self.ready),
            patch.object(ins.subprocess, "Popen", self.spawn),
            patch.object(ins.time, "sleep"),
        ]:
            guard.start()
            self.addCleanup(guard.stop)

    def test_create_isolated(self):
        self.listener.side_effect = [None, self.owner, self.owner]
        result = ins.launch(isolated=True)
        self.assertTrue(result["ok"] and result["started"])
        self.assertEqual(self.spawn.call_args.args[0], [str(self.exe), *self.flags])
        self.assertTrue(self.profile.is_dir())
        self.assertEqual(list(self.profile.iterdir()), [])
        self.ready.assert_called_once_with(9333)

    def test_existing(self):
        self.listener.return_value = self.owner
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9222"):
            result = ins.launch(9333, isolated=True)
            self.assertIn("DOUBAO_CDP_PORT=9333", result["msg"])
            self.assertFalse(result["started"])
            self.assertEqual(ins.verify_instance(9333), 17)
        self.spawn.assert_not_called()

    def test_normal_uses_configured_port_without_profile(self):
        normal = (17, self.exe, self.flags[:1])
        self.listener.side_effect = [None, normal, normal]
        self.assertTrue(ins.launch()["ok"])
        self.assertEqual(self.spawn.call_args.args[0], [str(self.exe), self.flags[0]])
        self.assertFalse(self.profile.exists())

    def test_refuse_conflicting_listener_before_contact(self):
        for image, args in [
            (self.root / "other.exe", self.flags),
            (self.exe, self.flags[:1]),
            (self.exe, [self.flags[0], "--user-data-dir=elsewhere"]),
            (self.exe, [self.flags[0], *self.flags]),
            (self.exe, ["--remote-debugging-port=9222", self.flags[1]]),
        ]:
            self.listener.return_value = (42, image, args)
            self.assertFalse(ins.launch(isolated=True)["ok"])
            with self.assertRaises(ins.CDPError):
                ins.verify_instance()
        self.spawn.assert_not_called()
        self.ready.assert_not_called()

    def test_no_default_port_or_implicit_isolation(self):
        self.assertFalse(ins.launch(9222, isolated=True)["ok"])
        self.assertFalse(ins.launch(9333, isolated="false")["ok"])
        self.listener.return_value = self.owner
        self.assertFalse(ins.launch()["ok"])
        self.spawn.assert_not_called()
        self.ready.assert_not_called()

    def test_port_reused_during_start(self):
        self.listener.side_effect = [None, (42, self.exe, self.flags[:1])]
        self.assertFalse(ins.launch(isolated=True)["ok"])
        self.spawn.assert_called_once()
        self.ready.assert_not_called()

    def test_cancel_and_timeout(self):
        with self.assertRaises(ins.CancelledError):
            ins.launch(isolated=True, cancel=lambda: True)
        self.spawn.assert_not_called()
        with patch.object(ins.time, "monotonic", side_effect=[0, 31]):
            self.assertFalse(ins.launch(isolated=True)["ok"])
        self.spawn.return_value.kill.assert_not_called()
        self.spawn.return_value.terminate.assert_not_called()


class Probe(unittest.TestCase):
    def test_version_endpoint(self):
        with patch.object(ins, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            for port in (9333, 9222):
                response.read.return_value = json.dumps({
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"
                }).encode()
                self.assertEqual(ins._ready(9333), port == 9333)
            response.read.return_value = b"not json"
            self.assertFalse(ins._ready(9333))

    def test_listener_inspection_fails_closed(self):
        with patch.dict(os.environ, SystemRoot="fake"), patch.object(ins.subprocess, "run") as run:
            run.return_value.stdout = b"[]"
            self.assertIsNone(ins._listener(9333))
            run.return_value.stdout = b'[{"address":"0.0.0.0","pid":2}]'
            with self.assertRaises(ins.CDPError):
                ins._listener(9333)
            run.side_effect = subprocess.TimeoutExpired("probe", 10)
            with self.assertRaises(ins.CDPError):
                ins._listener(9333)

    @unittest.skipUnless(sys.platform == "win32", "Windows argv")
    def test_windows_quoting(self):
        args = ["模拟 客户端.exe", "--remote-debugging-port=9333", "--user-data-dir=带 空格"]
        self.assertEqual(ins._argv(subprocess.list2cmdline(args)), args)


if __name__ == "__main__":
    unittest.main()
