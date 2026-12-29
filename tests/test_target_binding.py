"""Synthetic CDP targets and connections. No actual process, sockets or browser."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import cdp_client as cc, instances


def target(tid="page-A", url="doubao://doubao-chat/chat/convA"):
    return {"type": "page", "id": tid, "url": url,
            "webSocketDebuggerUrl": f"ws://127.0.0.1:9333/devtools/page/{tid}"}


class TargetBinding(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.response = self.http.return_value.getresponse.return_value
        self.response.status = 200
        self.tabs = [target()]
        self.response.read.side_effect = lambda: json.dumps(self.tabs).encode()
        self.tcp = Mock()
        self.raw = self.tcp.return_value
        self.raw.getpeername.return_value = ("127.0.0.1", 9333)
        self.upgrade = Mock()
        self.ws = self.upgrade.return_value
        self.ws.sock = self.raw
        self.ws.getstatus.return_value = 101
        self.verify = Mock(return_value=123)
        self.identity = Mock(return_value=(123, 400))
        for guard in [
            patch.dict(os.environ, DOUBAO_CDP_PORT="9333", DOUBAO_ISOLATED="1", DOUBAO_DESKTOP="interactive",
                       HTTP_PROXY="http://proxy.invalid", ALL_PROXY="http://proxy.invalid"),
            patch.object(instances, "verify_instance", self.verify),
            patch.object(instances.win_listener, "identity", self.identity),
            patch.object(cc, "HTTPConnection", self.http),
            patch.object(cc.socket, "create_connection", self.tcp),
            patch.object(cc, "create_connection", self.upgrade),
        ]:
            guard.start()
            self.addCleanup(guard.stop)

    def test_bind_and_reconnect(self):
        db = cc.DoubaoCDP().connect()
        self.assertEqual(db.port, 9333)
        self.http.assert_called_once_with("127.0.0.1", 9333, timeout=8)
        self.tcp.assert_called_once_with(("127.0.0.1", 9333), timeout=db.timeout)
        self.upgrade.assert_called_once_with(target()["webSocketDebuggerUrl"], socket=self.raw,
                                             timeout=db.timeout, suppress_origin=True, redirect_limit=0)
        self.assertEqual(self.verify.call_args_list, [call(9333, isolated=True)] * 3)
        self.tabs = [target("page-B"), target(url="doubao://doubao-chat/chat?tab=recent")]
        db._reconnect()
        self.assertEqual(self.verify.call_count, 6)
        self.assertEqual(self.upgrade.call_args.args[0], target()["webSocketDebuggerUrl"])
        self.tabs = [target("page-B")]
        with self.assertRaises(cc.CDPError):
            db._reconnect()
        self.assertIsNone(db.ws)
        self.assertEqual(self.upgrade.call_count, 2)

    def test_wrong_or_ambiguous_page(self):
        for self.tabs in ([target("one"), target("two")], [target(url="https://example.invalid/doubao-chat")],
                          [target(url="doubao://doubao-chat.example.invalid/chat")],
                          [target(url="doubao://doubao-chat/chatbox")], [target("bad/../id")],
                          [dict(target(), type="worker")], [], {}, None):
            with self.assertRaises(cc.CDPError):
                cc.DoubaoCDP().connect()
        self.tcp.assert_not_called()

    def test_bad_debugger_addresses(self):
        for address in ("ws://127.0.0.1:9222/devtools/page/page-A",
                        "ws://127.0.0.1:9333/devtools/page/page-B",
                        "ws://127.0.0.1:9333/devtools/page/page-A?port=9222",
                        "wss://127.0.0.1:9333/devtools/page/page-A",
                        "ws://localhost:9333/devtools/page/page-A",
                        "ws://127.0.0.1:9333" + "@" + "elsewhere.invalid/devtools/page/page-A"):
            self.tabs = [dict(target(), webSocketDebuggerUrl=address)]
            with self.assertRaises(cc.CDPError):
                cc.DoubaoCDP().connect()
        self.tcp.assert_not_called()

    def test_http_redirect_and_bad_version(self):
        self.response.status = 302
        with self.assertRaises(cc.CDPError):
            cc.DoubaoCDP().connect()
        self.http.return_value.close.assert_called_once()
        self.tcp.assert_not_called()
        self.response.status = 200
        for port in (9222, 9333):
            self.tabs = {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/v1"}
            self.assertEqual(cc.DoubaoCDP().is_alive(), port == 9333)

    def test_upgrade_must_be_exact(self):
        self.ws.getstatus.return_value = 302
        with self.assertRaises(cc.CDPError):
            cc.DoubaoCDP().connect()
        self.raw.close.assert_called_once()
        self.ws.getstatus.return_value = 101
        self.raw.getpeername.return_value = ("127.0.0.1", 9222)
        with self.assertRaises(cc.CDPError):
            cc.DoubaoCDP().connect()
        self.assertEqual(self.raw.close.call_count, 2)

    def test_pid_changes_during_or_after_connect(self):
        self.verify.side_effect = [123, 123, 456]
        db = cc.DoubaoCDP()
        with self.assertRaises(cc.CDPError):
            db.connect()
        self.raw.close.assert_called_once()
        self.assertIsNone(db.ws)
        self.verify.side_effect = [123, 123, 123, 456]
        db = cc.DoubaoCDP().connect()
        with self.assertRaises(cc.CDPError):
            db._reconnect()
        self.assertIsNone(db.ws)
        self.assertEqual(self.upgrade.call_count, 2)

    def test_reused_pid_cannot_reconnect(self):
        db = cc.DoubaoCDP().connect()
        self.identity.return_value = (123, 401)
        with self.assertRaises(cc.CDPError):
            db._reconnect()
        self.assertIsNone(db.ws)
        self.assertEqual(self.upgrade.call_count, 1)

    def test_background_loses_ownership_before_input(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"):
            db = cc.DoubaoCDP().connect()
            self.verify.side_effect = cc.CDPError("desktop became active")
            with self.assertRaises(cc.CDPError):
                db._call("Input.insertText", {"text": "trial"})
            self.ws.send.assert_not_called()

    def test_reject_wrong_endpoint_and_unverified_process(self):
        for wrong in (9222, 9444):
            with self.assertRaises((ValueError, cc.CDPError)):
                cc.DoubaoCDP(port=wrong).connect()
        self.verify.side_effect = cc.CDPError("not on the configured desktop")
        with self.assertRaises(cc.CDPError):
            cc.DoubaoCDP().connect()
        self.http.assert_not_called()
        self.tcp.assert_not_called()

    def test_legacy_launch(self):
        with patch.object(instances, "launch", return_value={"ok": True}) as launch:
            self.assertFalse(cc.launch_client(9222))
            self.assertFalse(cc.launch_client(9444))
            launch.assert_not_called()
            self.assertTrue(cc.launch_client())
            launch.assert_called_once_with(9333, isolated=True)

    def test_nonisolated(self):
        with patch.dict(os.environ, DOUBAO_ISOLATED="0"):
            cc.DoubaoCDP().connect()
        self.verify.assert_not_called()

    def test_mode_change_cannot_disable_verification(self):
        db = cc.DoubaoCDP()
        with patch.dict(os.environ, DOUBAO_ISOLATED="0"), self.assertRaises(cc.CDPError):
            db.connect()
        self.http.assert_not_called()

    def test_background_never_falls_back_to_main_port(self):
        with patch.dict(os.environ, DOUBAO_ISOLATED="0", DOUBAO_DESKTOP="background"):
            os.environ.pop("DOUBAO_CDP_PORT")
            self.assertEqual(cc.DoubaoCDP().port, 9444)
            with self.assertRaises((ValueError, cc.CDPError)):
                cc.DoubaoCDP(port=9222).connect()
            with self.assertRaises(cc.CDPError):
                cc.DoubaoCDP(port=9333).connect()
            with patch.object(instances, "launch", return_value={"ok": True}) as launch:
                self.assertTrue(cc.launch_client())
                launch.assert_called_once_with(9444, isolated=True)
            self.http.assert_not_called()
            self.tcp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
