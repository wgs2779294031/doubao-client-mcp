"""Offline idle policy tests. Real SQLite and lock, simulated client and clock."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import ANY, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import idle


class Idle(unittest.TestCase):
    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=str(build))
        self.addCleanup(temp.cleanup)

        def start(guard):
            self.addCleanup(guard.stop)
            return guard.start()

        start(patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name, DOUBAO_MCP_LOCK_DIR=temp.name,
                         DOUBAO_DESKTOP="background", DOUBAO_CDP_PORT="9444", DOUBAO_ISOLATED="1"))
        self.system = start(patch.object(idle, "sys", platform="win32"))
        self.clock = start(patch.object(idle, "monotonic", return_value=100.0))
        self.owner = start(patch.object(idle.win_listener, "identity", return_value=(7, 123)))
        self.verify = start(patch.object(idle.instances, "verified_identity", return_value=(7, 123)))
        start(patch.object(idle.instances, "_target", return_value=("exe", "profile")))
        self.update = start(patch.object(idle.instances, "check_update_safe", create=True))
        self.close = start(patch.object(idle.lifecycle, "_close", side_effect=self.request))
        start(patch.object(idle.instances, "launch", side_effect=AssertionError("unexpected launch")))

    @staticmethod
    def request(port, owner, *, before_request):
        before_request()

    def check(self, status, **kwargs):
        result = idle.release_if_idle(60, **kwargs)
        self.assertEqual(result["status"], status)
        self.assertEqual(result["stopped"], status == "stopped")
        self.assertEqual(result["ok"], status != "busy")

    def touch(self):
        with idle.window_lock(9444):
            self.assertTrue(idle.record_activity(9444))

    def test_no_process_or_history_and_new_activity(self):
        self.owner.return_value = None
        self.check("absent")
        self.verify.assert_not_called()
        self.owner.return_value = (7, 123)
        self.check("tracking")
        self.clock.return_value = 159
        self.check("active")
        self.touch()
        self.clock.return_value = 218
        self.check("active")
        self.update.assert_not_called()
        self.clock.return_value = 219
        self.check("stopped")
        self.check("attempted")
        self.update.assert_called_once_with("exe", "profile")
        self.close.assert_called_once_with(9444, (7, 123), before_request=ANY)

    def test_same_pid_reused_and_port_isolation(self):
        self.touch()
        self.clock.return_value = 170
        self.owner.return_value = self.verify.return_value = (7, 124)
        self.check("tracking")
        self.clock.return_value = 240
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9445"):
            self.assertFalse(idle.record_activity(9444))
            self.check("tracking")
        self.close.assert_not_called()
        self.check("stopped")
        self.close.assert_called_once_with(9444, (7, 124), before_request=ANY)

    def test_invalid_configuration(self):
        for env in (dict(DOUBAO_CDP_PORT="9222"), dict(DOUBAO_ISOLATED="bad"),
                    dict(DOUBAO_DESKTOP="interactive"), dict(DOUBAO_DESKTOP="bad")):
            with patch.dict(os.environ, **env):
                self.assertFalse(idle.record_activity())
                with self.assertRaises((ValueError, idle.CDPError)):
                    idle.release_if_idle(60)
        for seconds in (None, 0, -1, True, "60", 0.1):
            with self.assertRaises(ValueError):
                idle.release_if_idle(seconds)
        self.system.platform = "linux"
        self.assertFalse(idle.record_activity())
        with self.assertRaises(idle.CDPError):
            idle.release_if_idle(60)
        self.owner.assert_not_called()
        self.verify.assert_not_called()
        self.close.assert_not_called()

    def test_unverified_activity_invalidates_old_timer(self):
        self.touch()
        self.clock.return_value = 170
        self.verify.side_effect = idle.CDPError("inactive desktop not verified")
        with idle.window_lock(9444):
            self.assertFalse(idle.record_activity())
        self.verify.side_effect = None
        self.check("tracking")
        self.close.assert_not_called()

    def test_storage_failure_and_shutdown_during_preflight(self):
        self.touch()
        self.clock.return_value = 170
        with patch.object(idle, "database", side_effect=idle.sqlite3.OperationalError("busy")):
            with idle.window_lock(9444):
                self.assertFalse(idle.record_activity())
        self.check("tracking")
        self.clock.return_value = 240
        stop = threading.Event()
        self.update.side_effect = lambda *args: stop.set()
        with self.assertRaises(idle.CancelledError):
            idle.release_if_idle(60, stop.is_set)
        self.close.assert_not_called()

    def test_update_or_identity_change(self):
        self.touch()
        self.clock.return_value = 170
        self.update.side_effect = idle.CDPError("upgrading")
        self.check("busy")
        self.update.side_effect = None
        self.verify.side_effect = [(7, 123), (8, 124)]
        with self.assertRaises(idle.CDPError):
            idle.release_if_idle(60)
        self.close.assert_not_called()

    def test_preflight_refusal_can_be_checked_again(self):
        self.touch()
        self.clock.return_value = 170
        self.close.side_effect = idle.CDPError("draft or unfinished job")
        self.check("busy")
        self.close.side_effect = OSError("could not start a Windows session")
        with self.assertRaises(OSError):
            idle.release_if_idle(60)
        self.close.side_effect = self.request
        self.check("stopped")

    def test_unconfirmed_shutdown_not_repeated_until_new_activity(self):
        def refused(port, owner, *, before_request):
            before_request()
            raise idle.CDPError("exit not confirmed")

        self.touch()
        self.clock.return_value = 170
        self.close.side_effect = refused
        with self.assertRaisesRegex(idle.CDPError, "exit not confirmed"):
            idle.release_if_idle(60)
        self.check("attempted")
        with patch.object(idle.instances, "verified_identity", side_effect=idle.CDPError("uncertain")):
            self.assertFalse(idle.record_activity())
        idle._invalid(9444).touch()
        self.check("attempted")
        self.close.assert_called_once()
        self.touch()
        self.check("tracking")
        self.clock.return_value = 230
        self.close.side_effect = self.request
        self.check("stopped")

    def test_bound_listener_replaced_or_gone(self):
        owner = (7, 123)
        self.touch()
        self.clock.return_value = 170
        self.owner.return_value = (7, 124)
        self.check("detached", expected_owner=owner)
        self.owner.return_value = None
        self.check("absent", expected_owner=owner)
        self.owner.return_value = owner
        self.verify.side_effect = [owner, (8, 124)]
        self.check("detached", expected_owner=owner)
        self.close.assert_not_called()
        self.verify.side_effect = None
        self.close.side_effect = idle.lifecycle.OwnerChanged("replaced")
        self.check("detached", expected_owner=owner)
        self.close.side_effect = self.request
        self.check("stopped", expected_owner=owner)

    def test_cancellation_before_lock_and_during_final_claim(self):
        stop = threading.Event()
        stop.set()
        with patch.object(idle, "window_lock") as lock, self.assertRaises(idle.CancelledError):
            idle.release_if_idle(60, stop.is_set)
        lock.assert_not_called()
        with patch.object(idle, "window_lock"), self.assertRaises(idle.CancelledError):
            checks = iter((False, True))
            idle.release_if_idle(60, lambda: next(checks))
        self.owner.assert_not_called()
        self.touch()
        self.clock.return_value = 170
        stop.clear()

        def cancel_now(port, owner, *, before_request):
            stop.set()
            before_request()
            self.fail("unexpected shutdown")

        self.close.side_effect = cancel_now
        with self.assertRaises(idle.CancelledError):
            idle.release_if_idle(60, stop.is_set)
        self.close.side_effect = self.request
        stop.clear()

        def cancel_after_commit(port):
            stop.set()
            return (7, 123)

        with patch.object(idle.win_listener, "identity", side_effect=[(7, 123), (7, 124), (7, 124)]):
            self.check("detached", expected_owner=(7, 123))

        def delayed_cancel(port, owner, *, before_request):
            with patch.object(idle.win_listener, "identity", side_effect=cancel_after_commit):
                before_request()
            self.fail("unexpected shutdown")

        self.close.side_effect = delayed_cancel
        with self.assertRaises(idle.CancelledError):
            idle.release_if_idle(60, stop.is_set)
        self.close.side_effect = self.request

        def check_policy():
            # An observer can use a separate SQLite connection for cancellation.
            with idle._activity() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
            return False

        self.check("stopped", cancel=check_policy)

    def test_lease_is_per_port_and_unwinds_on_exception(self):
        self.touch()
        self.clock.return_value = 170
        with idle.lease():
            with self.assertRaises(RuntimeError), idle.lease():
                self.check("in_use")
                raise RuntimeError("interrupted")
            self.check("in_use")
            with patch.dict(os.environ, DOUBAO_CDP_PORT="9445"):
                self.check("tracking")
        self.check("stopped")

    def test_lease_is_disabled_outside_windows_background(self):
        with patch.object(idle, "window_lock") as lock:
            with patch.dict(os.environ, DOUBAO_DESKTOP="interactive"), idle.lease():
                pass
            self.system.platform = "linux"
            with idle.lease():
                pass
            lock.assert_not_called()

    def test_lease_blocks_another_process(self):
        code = r"""
from unittest.mock import patch
from doubao_client_mcp import idle
with patch.object(idle, "sys", platform="win32"), \
     patch.object(idle.win_listener, "identity", return_value=(7, 123)), \
     patch.object(idle.instances, "verified_identity", side_effect=AssertionError("unexpected probe")):
    print(idle.release_if_idle(60)["status"])
"""
        with idle.lease():
            child = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(ROOT),
                                   capture_output=True, timeout=30, check=True)
            self.assertEqual(child.stdout.strip(), b"in_use")

    @unittest.skipUnless(os.name == "nt", "Windows delete-on-close")
    def test_abrupt_process_exit_releases_lease(self):
        code = """
import os
from doubao_client_mcp import idle
with idle.lease():
    if idle._leased(9444):
        os._exit(0)
    os._exit(1)
"""
        subprocess.run([sys.executable, "-B", "-c", code], cwd=str(ROOT),
                       capture_output=True, timeout=30, check=True)
        self.check("tracking")

    def test_competing_checks(self):
        self.touch()
        self.clock.return_value = 170
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(idle.release_if_idle, [60, 60]))
        self.assertCountEqual([r["status"] for r in results], ["stopped", "attempted"])
        self.close.assert_called_once()

    def test_watch_disabled_and_cancelled(self):
        with patch.object(idle.threading, "Thread") as thread:
            with idle.watch(), idle.watch(0):
                thread.assert_not_called()
        entered = threading.Event()
        done = threading.Event()

        def wait_until_cancelled(seconds, cancel):
            entered.set()
            if cancel.__self__.wait(3):
                done.set()

        with patch.object(idle, "release_if_idle", side_effect=wait_until_cancelled):
            with idle.watch(1):
                self.assertTrue(entered.wait(3))
            self.assertTrue(done.is_set())


if __name__ == "__main__":
    unittest.main()
