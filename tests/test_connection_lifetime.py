"""Socket lifetimes and retry budgets, using only in-memory CDP peers."""
import gc
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import weakref

from websocket import WebSocket

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import cdp_client as cc


class Peer(WebSocket):
    """Real websocket-client close/shutdown behavior, no network transport."""

    def __init__(self, raw, event=None):
        super().__init__()
        raw._closed = False
        self.sock = raw
        self.connected = True
        self.sent = 0
        self.event = event

    def getstatus(self):
        return 101

    def send(self, data, *args):
        if isinstance(data, str):
            self.sent += 1
            self.mid = json.loads(data)["id"]

    def recv(self):
        if self.event == "close":
            self.send_close()
            return ""
        if self.event:
            raise self.event
        return json.dumps({"id": self.mid, "result": {"result": {"value": 12}}})

    def recv_frame(self):
        raise cc.WebSocketConnectionClosedException("test close")


class ConnectionLifetime(unittest.TestCase):
    def setUp(self):
        for guard in (
            patch.dict(os.environ, DOUBAO_ISOLATED="0", DOUBAO_DESKTOP="interactive",
                       DOUBAO_CDP_PORT="9333"),
            patch.object(cc, "HTTPConnection"),
            patch.object(cc.socket, "create_connection"),
            patch.object(cc, "create_connection"),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        self.db = cc.DoubaoCDP()
        self.reply = cc.HTTPConnection.return_value.getresponse.return_value
        self.reply.status = 200
        self.page("A")
        self.raw = cc.socket.create_connection.return_value
        self.raw.getpeername.return_value = ("127.0.0.1", 9333)
        self.peer = Peer(self.raw)
        cc.create_connection.return_value = self.peer

    def page(self, name):
        self.reply.read.return_value = json.dumps([dict(
            id=name, type="page", url="doubao://doubao-chat/chat/abcd",
            webSocketDebuggerUrl="ws://127.0.0.1:9333/devtools/page/" + name)])

    def test_repeat_close_frames_release_handles_and_objects(self):
        refs = weakref.WeakSet()
        for _ in range(1000):
            raw = Mock()
            ws = Peer(raw, "close")
            refs.add(ws)
            self.db.ws = ws
            for _ in range(5):
                ws.event = None
                self.assertEqual(self.db.ev("12", read_only=True), 12)
            ws.event = "close"
            with self.assertRaises(cc.CDPError):
                self.db._call("Input.insertText")
            self.db.close()
            self.db.close()
            raw.close.assert_called_once()
            self.assertEqual(ws.sent, 6)
        del ws
        gc.collect()
        self.assertFalse(refs)
        cc.create_connection.assert_not_called()

    def test_close_frame_reconnects_once_with_remaining_budget(self):
        old = Peer(Mock(), "close")
        self.db.ws = old
        self.db._target_id = "A"
        clock = [0]

        def tcp(peer, timeout):
            clock[0] += 1
            return self.raw

        cc.socket.create_connection.side_effect = tcp
        with patch.object(cc.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(self.db.ev("12", timeout=2000, read_only=True), 12)
        self.assertIsNone(old.sock)
        self.assertEqual((old.sent, self.peer.sent), (1, 1))
        self.assertEqual(cc.HTTPConnection.call_args.kwargs["timeout"], 3)
        self.assertEqual(cc.socket.create_connection.call_args.kwargs["timeout"], 3)
        self.assertEqual(cc.create_connection.call_args.kwargs["timeout"], 2)
        self.assertEqual(self.raw.settimeout.call_args_list[0].args, (2,))
        self.assertEqual(self.peer.gettimeout(), self.db.timeout)
        self.db.close()
        self.raw.close.assert_called_once()

    def test_missing_original_page_never_rebinds(self):
        self.db.ws = Peer(Mock(), ConnectionResetError())
        self.db._target_id = "A"
        self.page("B")
        with self.assertRaises(cc.CDPError):
            self.db.ev("12", read_only=True)
        self.assertIsNone(self.db.ws)
        self.assertEqual(self.db._target_id, "A")
        self.reply.close.assert_called_once()
        cc.socket.create_connection.assert_not_called()

    def test_cancel_and_timeout_release_transport(self):
        with self.assertRaises(cc.CancelledError):
            with self.db:
                self.db.wait_for_answer(cancel_check=lambda: True)
        self.assertEqual(self.peer.sent, 0)
        self.raw.close.assert_called_once()
        for method in ("Input.insertText", "Page.captureScreenshot", "Runtime.evaluate"):
            raw = Mock()
            ws = Peer(raw, cc.WebSocketTimeoutException("stalled"))
            self.db.ws = ws
            with self.assertRaises(cc.CDPError):
                self.db._call(method, _read_only=True)
            self.assertEqual(ws.sent, 1)
            raw.close.assert_called_once()
            self.db.close()
        self.assertEqual(cc.create_connection.call_count, 1)

    def test_interrupted_upgrade_releases_raw_socket(self):
        cc.create_connection.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.db.connect()
        self.raw.close.assert_called_once()
        self.assertIsNone(self.db.ws)

    def test_expired_tcp_budget_stops_before_handshake(self):
        self.db.ws = Peer(Mock(), "close")
        clock = [0]

        def tcp(peer, timeout):
            clock[0] += timeout
            return self.raw

        cc.socket.create_connection.side_effect = tcp
        with patch.object(cc.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(cc.CDPError):
                self.db.ev("12", timeout=1000, read_only=True)
        self.raw.close.assert_called_once()
        cc.create_connection.assert_not_called()
        self.assertIsNone(self.db._retry_deadline)

    def test_second_disconnect_stops_after_one_retry(self):
        old = Peer(Mock(), "close")
        self.db.ws = old
        self.db._target_id = "A"
        self.peer.event = ConnectionResetError()
        with self.assertRaises(cc.CDPError):
            self.db.ev("12", read_only=True)
        self.assertEqual((old.sent, self.peer.sent), (1, 1))
        self.assertIsNone(old.sock)
        self.raw.close.assert_called_once()
        cc.create_connection.assert_called_once()

    def test_repeated_cross_page_samples_respect_deadline_and_cancel(self):
        def setup():
            self.db._checked_conversation = Mock(side_effect=[
                {"conversation_id": ""}, {"conversation_id": "local_a"},
                {"conversation_id": ""}, {"conversation_id": "local_b"}])
            self.db._nodes = Mock(return_value=[])
            self.db.choices = Mock(return_value={})
            self.db.blocking_dialog = Mock(return_value={})

        setup()
        with patch.object(cc, "time") as clock:
            clock.monotonic.side_effect = [0, 1, 2]
            result = self.db._poll_turn(2, 1, None, sending=True)
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.db._nodes.call_count, 2)
        setup()
        with self.assertRaises(cc.CancelledError):
            with self.db:
                self.db._poll_turn(60, 1, Mock(side_effect=[False, True]), sending=True)
        self.assertEqual(self.db._nodes.call_count, 1)
        self.assertEqual(self.peer.sent, 0)
        self.raw.close.assert_called_once()

    def test_wait_does_not_depend_on_wall_clock(self):
        self.db._checked_conversation = Mock(return_value={"conversation_id": "local_x"})
        with patch.object(cc, "time") as clock:
            clock.time.side_effect = AssertionError("wall clock")
            clock.monotonic.side_effect = [0, 1, 2]
            result = self.db._poll_turn(2, 1, None, sending=True)
        self.assertEqual(result["status"], "running")
        self.assertEqual(clock.sleep.call_count, 1)


if __name__ == "__main__":
    unittest.main()
