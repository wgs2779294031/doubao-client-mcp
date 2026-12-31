"""Process-bound timer and changing policies, never starts a desktop or a watcher."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import idle, managed as m

PORT = 9548
OWNER = (81, 932)


class Timer(unittest.TestCase):
    def guard(self, obj, key, **kwargs):
        item = patch.object(obj, key, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name, DOUBAO_CDP_PORT=str(PORT),
                         DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1", DOUBAO_MCP_LOCK_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.guard(idle, "sys", platform="win32")
        self.clock = self.guard(m.time, "monotonic", return_value=100.)
        self.guard(idle, "monotonic", new=self.clock)
        self.verify = self.guard(m.instances, "verified_identity", return_value=OWNER)
        self.owner = self.guard(m.win_listener, "identity", return_value=OWNER)
        self.guard(m.instances, "launch", side_effect=AssertionError("watcher cannot launch a client"))
        self.guard(idle.lifecycle, "_close", side_effect=AssertionError("unexpected shutdown"))
        self.guard(subprocess, "CREATE_NO_WINDOW", new=0x08000000, create=True)
        self.spawn = self.guard(m.subprocess, "Popen")
        self.alive = self.guard(m, "running", return_value=True)
        self.check = self.guard(idle, "release_if_idle", return_value={"status":"stopped"})
        self.exited = Mock(return_value=False)
        self.assertTrue(idle.record_activity(PORT))

    def tick(self):
        return m._tick(PORT, OWNER, self.exited)

    def test_scope_resets_even_on_error(self):
        self.assertIsNone(m.seconds())
        with m.session(23):
            with self.assertRaises(ValueError), m.session(5):
                self.assertEqual(m.seconds(), 5)
                raise ValueError
            self.assertEqual(m.seconds(), 23)
        self.assertIsNone(m.seconds())

    def test_single_hidden_worker_uses_our_interpreter_and_no_prompts(self):
        self.alive.side_effect = [False, True, True]
        self.spawn.return_value.poll.return_value = None
        private = "synthetic input that must not be forwarded"
        with patch.object(sys, "argv", ["tool", "--args", private]):
            m.arm(66, PORT)
            m.arm(90, PORT)
        self.spawn.assert_called_once()
        command = self.spawn.call_args.args[0]
        opts = self.spawn.call_args.kwargs
        self.assertEqual(command[0], sys.executable)
        self.assertIn("-I", command)
        self.assertNotIn(private, str(command))
        self.assertEqual(opts["creationflags"], 0x08000000)
        self.assertTrue(opts["close_fds"])
        for channel in ("stdin", "stdout", "stderr"):
            self.assertEqual(opts[channel], subprocess.DEVNULL)
        self.assertEqual(Path(opts["env"]["DOUBAO_MCP_STATE_DIR"]).resolve(), self.root.resolve())
        self.assertEqual(opts["env"]["DOUBAO_CDP_PORT"], str(PORT))
        self.assertEqual(m._policy(PORT, OWNER)[0], 90)
        self.assertIsNone(m._policy(PORT, (OWNER[0], 666)))

    def test_incompatible_identity_and_port_never_start(self):
        with self.assertRaises(m.CDPError):
            m.arm(30, 9222)
        self.verify.return_value = (81, 933)
        with self.assertRaises(m.CDPError):
            m.arm(30, PORT)
        with self.assertRaises(ValueError):
            m.arm(0, PORT)
        self.spawn.assert_not_called()

    def test_immediate_child_failure_warns(self):
        self.alive.return_value = False
        self.spawn.return_value.poll.return_value = 1
        with self.assertRaises(m.CDPError):
            m.arm(17, PORT)

    def test_deadline_refresh_and_shorter_policy(self):
        m.arm(120, PORT)
        self.clock.return_value = 212.
        self.assertEqual(self.tick(), m._Tick("tracking", 8., 120))
        self.assertTrue(idle.record_activity(PORT))
        m.arm(12, PORT)
        self.clock.return_value = 223.
        self.assertEqual(self.tick(), m._Tick("tracking", 1., 12))
        self.check.assert_not_called()
        self.clock.return_value = 224.
        self.assertEqual(self.tick()[0], "stopped")
        self.assertEqual(self.check.call_args.kwargs["expected_owner"], OWNER)
        self.assertEqual(self.check.call_args.args[0], 12)
        cancel = self.check.call_args.args[1]
        self.assertFalse(cancel())
        m.arm(120, PORT)
        self.assertTrue(cancel())

    def test_owner_changed_or_prior_uncertain_exit(self):
        m.arm(10, PORT)
        self.clock.return_value = 300.
        with idle._activity() as db:
            db.execute("UPDATE idle_activity SET attempted=1")
        self.assertEqual(self.tick()[0], "attempted")
        for who in (None, (81, 933), (82, 932)):
            self.owner.return_value = who
            self.assertEqual(self.tick()[0], "detached")
        self.check.assert_not_called()

    def test_large_timeout_still_checks_for_changes(self):
        m.arm(10**400, PORT)
        self.assertEqual(self.tick(), m._Tick("tracking", 30, 10**400))
        self.check.assert_not_called()

    def test_worker_survives_transient_errors_and_exits_after_owner(self):
        self.guard(m.win_listener, "watch_exit", return_value=nullcontext(self.exited))
        self.guard(m, "_singleton", return_value=nullcontext(True))
        err = sqlite3.OperationalError("sensitive diagnostic")
        self.guard(m, "_tick", side_effect=[err, m._Tick("tracking", 6., 60)])
        self.exited.side_effect = [False,False,False,True]
        m._worker(PORT, OWNER)
        report = json.loads((self.root / "background" / ("managed-%d.json" % PORT)).read_bytes())
        self.assertEqual(report["status"], "exited")
        self.assertEqual(set(report), {"at","status","port","seconds","target","created","worker"})
        self.check.assert_not_called()

    def test_duplicate_worker_quits_without_a_check(self):
        self.guard(m.win_listener, "watch_exit", return_value=nullcontext(self.exited))
        self.guard(m, "_singleton", return_value=nullcontext(False))
        tick = self.guard(m, "_tick")
        m._worker(PORT, OWNER)
        tick.assert_not_called()
        self.exited.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows kernel event")
    def test_real_singleton_is_per_process_lifetime(self):
        other = (OWNER[0], OWNER[1]+1)
        with m._singleton(PORT, OWNER) as first:
            self.assertTrue(first)
            with m._singleton(PORT, OWNER) as again, m._singleton(PORT, other) as separate:
                self.assertFalse(again)
                self.assertTrue(separate)
        with m._singleton(PORT, OWNER) as new:
            self.assertTrue(new)


if __name__ == "__main__":
    unittest.main()
