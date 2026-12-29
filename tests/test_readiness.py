"""Deterministic background startup. No desktop, network, sleep, or account needed."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import server as srv
from doubao_client_mcp.cdp_client import CDPError, CancelledError


class Readiness(unittest.TestCase):
    def setUp(self):
        self.launch = Mock(return_value=dict(ok=True, started=True, port=9444, pid=11,
                                            isolated=True, desktop_verified=True, msg="old"))
        self.identity = Mock(return_value=(11, 88))
        self.ready = dict(port=9444, logged_in=True, usable=True, desktop_verified=True)
        self.login = dict(port=9444, logged_in=False, loading=False)
        self.loading = dict(port=9444, loading=True)
        self.status = Mock(return_value=self.ready)
        self.elapsed = 0

        def tick(delay):
            self.elapsed += delay
        for guard in (patch.dict(os.environ, DOUBAO_DESKTOP="background", DOUBAO_CDP_PORT="9444",
                                 DOUBAO_ISOLATED="1"),
                      patch.object(srv.instances, "launch", self.launch),
                      patch.object(srv.instances, "verified_identity", self.identity),
                      patch.object(srv, "tool_doubao_status", self.status),
                      patch.object(srv.time, "monotonic", lambda: self.elapsed),
                      patch.object(srv.time, "sleep", tick)):
            guard.start()
            self.addCleanup(guard.stop)

    def test_wait_for_the_same_owner(self):
        self.status.side_effect = [self.loading, self.login, self.login, self.ready]
        ready = srv.tool_doubao_launch(wait_ready=5)
        self.assertTrue(ready["ok"] and ready["usable"] and ready["desktop_verified"])
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.identity.call_count, 5)
        self.assertNotIn("msg", ready)

    def test_old_interface_and_failed_launch_do_not_probe(self):
        self.assertEqual(srv.tool_doubao_launch(), self.launch.return_value)
        self.launch.return_value = {"ok": False, "error": "busy"}
        self.assertEqual(srv.tool_doubao_launch(wait_ready=2), self.launch.return_value)
        self.status.assert_not_called()

    def test_timeout_login_and_unexpected_dialog(self):
        for states, value in (([self.loading]*5, "not_ready"), ([self.login]*3, "login_required"),
                              ([dict(self.loading, health={"dialog": {"text": "private"}})], "blocked"),
                              ([dict(self.ready, desktop_verified=False)]*5, "not_ready")):
            self.status.side_effect = states
            out = srv.tool_doubao_launch(wait_ready=4)
            self.assertEqual(out["status"], value)
            self.assertFalse(out["ok"] or out["usable"])
            self.assertNotIn("private", json.dumps(out))

    def test_invalid_owner_or_context(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="interactive"), self.assertRaises(ValueError):
            srv.tool_doubao_launch(wait_ready=1)
        self.launch.assert_not_called()
        self.identity.side_effect = [(11, 88), (11, 89)]
        with self.assertRaises(CDPError):
            srv.tool_doubao_launch(wait_ready=2)
        for value in (-1, True, "3"):
            with self.assertRaises(ValueError):
                srv._validate_args("doubao_launch", {"wait_ready": value})

    def test_cancel_no_new_launch(self):
        with self.assertRaises(CancelledError):
            srv.tool_doubao_launch(cancel=lambda: True, wait_ready=5)
        self.status.assert_not_called()
        self.launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
