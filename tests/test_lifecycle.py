"""No real Windows access or process lifecycle requests in this module."""
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import idle, lifecycle as life, server


class ClientLifecycle(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, DOUBAO_CDP_PORT="9444",
                         DOUBAO_ISOLATED="1", DOUBAO_DESKTOP="background")
        env.start()
        self.addCleanup(env.stop)
        self.ref = (187, 691)
        self.exit = Mock()
        self.exited = Mock(return_value=True)
        self.receipt = Mock(return_value=None)
        self.session = Mock(return_value=nullcontext(self.exit))
        self.client = Mock()
        self.client._local_json.return_value = [
            dict(type="page", url="doubao://doubao-chat/chat/abcd"),
            dict(type="page", url="doubao://doubao-background/"),
            dict(type="page", url="doubao://doubao-launcher/"),
        ]
        self.client.blocking_dialog.return_value = None
        self.client.choices.return_value = []
        self.client.task_state.return_value = {"working": False}
        self.client.current_conversation.return_value = {}
        self.client.ev.return_value = True
        self.owner = Mock(return_value=self.ref)
        self.proof = Mock(return_value=self.ref)
        self.desktop = Mock()
        self.desktop.on_desktop.side_effect = lambda port, fn: fn()
        self.launch = Mock(return_value=dict(ok=True, pid=187, started=True))
        self.pending = Mock(return_value=False)
        self.clock = Mock()
        self.context = Mock()
        self.context.__enter__ = Mock(return_value=self.client)
        self.context.__exit__ = Mock(return_value=False)
        for guard in (
                patch.object(life, "window_lock", return_value=nullcontext()),
                patch.object(life, "_single_client", self.session),
                patch.object(life, "_login_reference", self.receipt),
                patch.object(life.win_listener, "watch_exit", return_value=nullcontext(self.exited), create=True),
                patch.object(life, "desktop", self.desktop),
                patch.object(life, "DoubaoCDP", return_value=self.context,
                             _LOGIN_JS="false", _ATTACHED_JS="false"),
                patch.object(life.instances, "verified_identity", self.proof),
                patch.object(life.instances, "_target", return_value=(Path("mock"), Path("dir"))),
                patch.object(life.instances, "_owner", return_value=187),
                patch.object(life.instances, "_unused_profile"),
                patch.object(life.instances, "launch", self.launch),
                patch.object(life.win_listener, "identity", self.owner),
                patch.object(life.jobs, "has_unfinished", self.pending),
                patch.object(life, "time", self.clock),
                patch.object(sys, "stderr", io.StringIO())):
            guard.start()
            self.addCleanup(guard.stop)
        self.clock.monotonic.return_value = 0.0

    def test_only_local_commands_can_login_and_stop(self):
        for name in ("login", "stop_background", "doubao_login", "doubao_stop_background"):
            self.assertNotIn(name, server.DISPATCH)
        for option, login in [("--login", True), ("--stop-background", False)]:
            with patch.object(sys, "argv", ["mcp", option]), patch.object(sys, "stdout", io.StringIO()), \
                    patch.object(life, "manage", return_value=dict(ok=True)) as run:
                server.cli()
                run.assert_called_once_with(login)

    def test_empty_or_already_signed_in(self):
        self.owner.return_value = None
        self.assertFalse(life.manage(False)["stopped"])
        self.owner.return_value = self.ref
        self.assertFalse(life.manage(True)["started"])
        self.launch.assert_not_called()
        self.exit.assert_not_called()

    def test_never_use_primary(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0",
                        DOUBAO_CDP_PORT="9222"):
            for action in (False, True):
                with self.assertRaises(life.CDPError):
                    life.manage(action)
        self.owner.assert_not_called()
        self.launch.assert_not_called()

    def test_unknown_and_foreground_owner(self):
        self.desktop.verify.side_effect = life.CDPError("not on our desktop")
        with self.assertRaises(life.CDPError):
            life.manage(False)
        self.desktop.verify.side_effect = None
        with patch.object(life.instances, "_owner", return_value=123), self.assertRaises(life.CDPError):
            life.manage(True)
        self.exit.assert_not_called()
        self.launch.assert_not_called()

    def test_shutdown_only_when_confirmed_idle(self):
        self.owner.side_effect = [self.ref, None, None]
        result = life.manage(False)
        self.assertTrue(result["stopped"])
        self.exit.assert_called_once_with()
        self.session.assert_called_once_with(self.ref)
        self.desktop.ensure_single_window.assert_called_once_with(9444, 187, True)
        self.assertEqual(self.proof.call_count, 2)
        self.launch.assert_not_called()

    def test_pending_jobs_and_unconfirmed_turns(self):
        self.pending.return_value = True
        with self.assertRaises(life.CDPError):
            life.manage(False)
        self.exit.assert_not_called()
        self.session.assert_not_called()

    def test_before_request_after_last_check_or_never(self):
        claim = Mock()
        for target, method, value in ((life.jobs, "has_unfinished", True), (self.client, "ev", False),
                                      (self.client, "choices", ["choice"]),
                                      (self.client, "task_state", {"working": True})):
            with patch.object(target, method, return_value=value), self.assertRaises(life.CDPError):
                life._close(9444, self.ref, before_request=claim)
        self.desktop.ensure_single_window.side_effect = life.CDPError("native dialog")
        with self.assertRaises(life.CDPError):
            life._close(9444, self.ref, before_request=claim)
        self.desktop.ensure_single_window.side_effect = None
        self.proof.side_effect = [self.ref, (187, 692)]
        with self.assertRaises(life.OwnerChanged):
            life._close(9444, self.ref, before_request=claim)
        claim.assert_not_called()
        self.exit.assert_not_called()
        self.proof.side_effect = None
        claim.side_effect = life.CDPError("cancelled or stale")
        with self.assertRaises(life.CDPError):
            life._close(9444, self.ref, before_request=claim)
        self.exit.assert_not_called()
        order = Mock()
        order.attach_mock(self.proof, "proof")
        order.attach_mock(self.exit, "request")
        self.owner.return_value = None
        life._close(9444, self.ref, before_request=order.claim)
        self.assertEqual(order.mock_calls, [call.proof(9444), call.proof(9444), call.claim(), call.request()])

    def test_receipt_or_identity_changed(self):
        self.proof.side_effect = [self.ref, (self.ref[0], 992)]
        with self.assertRaises(life.CDPError):
            life.manage(False)
        self.exit.assert_not_called()

    def test_idle_claim_on_desktop_worker(self):
        # Exercise the actual idle -> lifecycle -> SQLite callback path across
        # threads. Only the simulated Windows request can remove the listener.
        build = Path(__file__).resolve().parents[1] / "build"
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(build)) as folder, \
                patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=folder, DOUBAO_MCP_LOCK_DIR=folder), \
                patch.object(idle, "sys", platform="win32"), \
                patch.object(idle, "monotonic", return_value=100) as clock, \
                patch.object(life.instances, "check_update_safe"), ThreadPoolExecutor(1) as pool:
            self.desktop.on_desktop.side_effect = lambda port, fn: pool.submit(fn).result()
            self.exit.side_effect = lambda: setattr(self.owner, "return_value", None)
            self.assertEqual(idle.release_if_idle(60)["status"], "tracking")
            clock.return_value = 160
            for target, method, value in [(life.jobs, "has_unfinished", True), (self.client, "ev", False),
                                          (self.client, "blocking_dialog", {"text": "unsaved"})]:
                with patch.object(target, method, return_value=value):
                    self.assertEqual(idle.release_if_idle(60)["status"], "busy")
            self.exit.assert_not_called()
            result = idle.release_if_idle(60, expected_owner=self.ref)
            self.assertTrue(result["stopped"])
            self.exit.assert_called_once_with()

    def test_busy_draft_modal_or_extra_page(self):
        for method, value in (
            ("task_state", {"working": True}), ("choices", ["pick"]),
            ("blocking_dialog", {"text": "unsaved"}), ("ev", False), ("ev", None),
            ("_local_json", [dict(type="page", url="https://other.invalid")]),
        ):
            with self.subTest(method=method), patch.object(self.client, method, return_value=value), \
                    self.assertRaises(life.CDPError):
                life.manage(False)
        self.exit.assert_not_called()

    def test_blocked_native_window(self):
        self.desktop.ensure_single_window.side_effect = life.CDPError("native dialog")
        with self.assertRaises(life.CDPError):
            life.manage(False)
        self.exit.assert_not_called()

    def test_no_force_or_retry_after_failure(self):
        self.exit.side_effect = OSError("shutdown refused")
        with self.assertRaises(OSError):
            life.manage(False)
        self.exit.assert_called_once_with()
        self.launch.assert_not_called()

    def test_unverified_login_does_not_close_a_running_instance(self):
        self.client.ev.return_value = False
        self.context.status.return_value = {"logged_in": None}
        with self.assertRaises(life.CDPError):
            life.manage(True)
        self.exit.assert_not_called()
        self.launch.assert_not_called()

    def test_login_closes_only_after_three_stable_checks(self):
        modes = []
        def spawn(*args):
            modes.append(life.background_desktop())
            return dict(ok=True, pid=187, started=True)
        self.launch.side_effect = spawn
        self.owner.side_effect = [None, None, self.ref, self.ref, self.ref, self.ref, None, None]
        with patch.object(life, "_logged_in", side_effect=[False, True, True, True, True]):
            result = life.manage(True)
        self.assertEqual(modes, [False, True])
        self.assertTrue(result["desktop_verified"] and result["logged_in"])
        self.exit.assert_called_once_with()
        self.assertTrue(life.background_desktop())

    def test_does_not_adopt_existing_foreground_process(self):
        self.desktop.verify.side_effect = life.CDPError("foreground")
        for receipt in [None, (187, 692), (188, 691)]:
            self.receipt.return_value = receipt
            with self.assertRaises(life.CDPError):
                life.manage(True)
        self.launch.assert_not_called()
        self.exit.assert_not_called()

    def test_no_takeover_when_process_changes_or_appears_during_login(self):
        self.desktop.verify.side_effect = life.CDPError("unknown")
        self.receipt.return_value = self.ref
        self.owner.side_effect = [self.ref, (222, 722)]
        with self.assertRaises(life.CDPError):
            life.manage(True)
        self.launch.assert_not_called()
        self.owner.side_effect = [None, None]
        self.launch.return_value = dict(ok=True, pid=187, started=False)
        with self.assertRaises(life.CDPError):
            life.manage(True)
        self.exit.assert_not_called()

    def test_resume_only_our_login_receipt(self):
        self.desktop.verify.side_effect = life.CDPError("not on hidden desktop")
        self.receipt.return_value = self.ref
        self.owner.side_effect = [self.ref, self.ref, self.ref, self.ref, self.ref, None]
        result = life.manage(True)
        self.assertTrue(result["logged_in"])
        self.exit.assert_called_once_with()
        self.launch.assert_called_once_with(9444, True)

    def test_disappearing_port_is_not_proof_of_exit(self):
        self.owner.side_effect = [self.ref, None]
        self.exited.return_value = False
        with self.assertRaises(life.CDPError):
            life.manage(False)
        self.exit.assert_called_once_with()
        self.exited.assert_called_once_with(15000)
        self.launch.assert_not_called()

    def test_login_timeout_preserves_window_and_restores_environment(self):
        self.owner.side_effect = [None, None]
        self.clock.monotonic.side_effect = [0, 301]
        with patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0"):
            with self.assertRaises(life.CDPError):
                life.manage(True)
            self.assertEqual(os.environ["DOUBAO_ISOLATED"], "0")
            self.assertFalse(life.background_desktop())
        self.assertEqual(self.launch.call_args_list, [call(9444, True)])
        self.exit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
