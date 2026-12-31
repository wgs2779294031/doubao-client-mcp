"""No desktop, subprocess or live database is required for these snapshots."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import background_status as view, idle, instances, jobs, managed, runtime, server


class BackgroundStatus(unittest.TestCase):
    def guard(self, obj):
        result = obj.start()
        self.addCleanup(obj.stop)
        return result

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "read only #✓"
        self.owner = (17, 99123456789)
        self.tool = "doubao_background_status"
        self.guard(patch.dict(os.environ, DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1",
                              DOUBAO_CDP_PORT="9444", DOUBAO_MCP_STATE_DIR=str(self.root),
                              DOUBAO_MCP_USAGE="1", SystemRoot=str(self.root)))
        self.guard(patch.object(view.sys, "platform", "win32"))
        self.listener = self.guard(patch.object(view.win_listener, "identity", return_value=self.owner))
        self.identity = self.guard(patch.object(instances, "verified_identity", return_value=self.owner))
        self.live = self.guard(patch.object(managed, "running", return_value=True))
        self.page = self.guard(patch.object(server, "tool_doubao_status", return_value=dict(
            cdp_alive=True, usable=True, logged_in=True, desktop_verified=True, health={},
            title="private title", page_url="hidden", warnings=["private"])))
        self.guard(patch.object(view.time, "monotonic", return_value=157.3))
        self.guard(patch.object(view.subprocess, "run", side_effect=AssertionError("unexpected process")))
        for module, name in [(server, "window_lock"), (server, "tool_doubao_launch"), (idle, "lease"),
                             (idle, "release_if_idle"), (idle, "record_activity"), (managed, "arm")]:
            self.guard(patch.object(module, name, side_effect=AssertionError(name)))

    def call(self, **args):
        with managed.session(90):
            return server._invoke(self.tool, args)

    def bind(self, stamp=100, owner=None, attempted=0):
        with idle._activity() as db:
            db.execute("CREATE TABLE IF NOT EXISTS managed_idle(port INTEGER PRIMARY KEY, "
                       "pid INTEGER, created INTEGER, seconds TEXT)")
            db.execute("INSERT OR REPLACE INTO managed_idle VALUES(9444,?,?,?)",
                       (*(owner or self.owner), "80"))
            db.execute("INSERT OR REPLACE INTO idle_activity VALUES(9444,?,?,?,?)",
                       (*(owner or self.owner), stamp, attempted))

    def test_fresh_cli_and_stdio_have_no_side_effects(self):
        self.listener.return_value = None
        self.assertTrue(server._cached_call(dict(name=self.tool)))
        self.assertNotIn(self.tool, server.CDP_TOOLS)
        with patch.object(sys, "argv", ["client", "--managed-background", "--call", self.tool,
                                        "--args", '{"probe":false}']), redirect_stdout(io.StringIO()) as output:
            server.cli()
        status = json.loads(output.getvalue())
        self.assertEqual(status["status"], "offline")
        self.assertEqual(status["timer"]["state"], "inactive")
        self.assertEqual(status["tasks"]["uncollected"], 0)
        with patch.object(server, "_reply") as reply:
            server._handle_tool_call(1, dict(name=self.tool, arguments=dict(probe=False)))
        self.assertFalse(reply.call_args.args[1]["isError"])
        for bad in ({"probe": 1}, {"limit": -1}, {"limit": True}, {"limit": 101}, {"stop": True}):
            with self.assertRaises(ValueError):
                server._validate_args(self.tool, bad)
        self.assertFalse(self.root.exists())
        self.page.assert_not_called()
        self.identity.assert_not_called()

    def test_non_background_never_checks_main(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0", DOUBAO_CDP_PORT="9222"):
            self.assertEqual(self.call()["status"], "unsupported")
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9222"), self.assertRaises(ValueError):
            self.call()
        self.listener.assert_not_called()
        self.page.assert_not_called()

    def test_uses_active_interval_and_leaves_databases_untouched(self):
        self.bind()
        folder = runtime.state_dir()
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}
        out = self.call()
        self.assertTrue(out["desktop_verified"] and out["logged_in"] and out["usable"])
        self.assertNotIn("private", json.dumps(out))
        timer = out["timer"]
        self.assertEqual(timer["configured_seconds"], 90)
        self.assertEqual(timer["timeout_seconds"], 80)
        self.assertEqual(timer["elapsed_seconds"], 57)
        self.assertEqual(timer["remaining_seconds"], 23)
        self.assertEqual(timer["state"], "tracking")
        self.page.reset_mock()
        self.assertIsNone(self.call(probe=False)["logged_in"])
        self.page.assert_not_called()
        self.assertEqual(before, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()})

    def test_old_binding_missed_watcher_invalid_stamp_and_uncertain_request(self):
        self.bind(owner=(self.owner[0], self.owner[1]-1))
        self.assertEqual(self.call()["timer"]["state"], "unbound")
        self.bind(stamp=999)
        self.assertEqual(self.call()["timer"]["state"], "invalid_activity")
        self.bind()
        (runtime.state_dir() / "idle-9444.invalid").touch()
        self.assertEqual(self.call()["timer"]["state"], "invalid_activity")
        self.bind(attempted=1)
        timer = self.call()["timer"]
        self.assertEqual(timer["state"], "attempted")
        self.assertIsNone(timer["remaining_seconds"])
        self.live.return_value = False
        self.assertEqual(self.call()["timer"]["state"], "watcher_missing")
        self.listener.return_value = None
        self.live.return_value = True
        self.assertEqual(self.call(probe=False)["timer"]["state"], "detaching")

    def test_does_not_mix_historical_reasons_with_current_blockers(self):
        self.bind(stamp=35)
        path = runtime.state_dir() / "managed-9444.json"
        last = dict(port=9444, target=17, created=self.owner[1], activity=35, seconds=80,
                    status="busy", reason="draft", extra="private")
        path.write_text(json.dumps(last))
        (path.parent / "idle-9444-example.lease").touch()
        jobs.reserve({"question": "private"}, "private")
        out = self.call(limit=0)
        self.assertTrue(out["tasks"]["known"])
        self.assertEqual(out["tasks"]["tasks"], [])
        self.assertEqual(out["timer"]["remaining_seconds"], 0)
        self.assertEqual(out["timer"]["last_blocker"]["code"], "draft")
        self.assertEqual([r["code"] for r in out["blockers"]], ["lease", "pending_tasks"])
        self.assertNotIn("private", json.dumps(out))
        for key, value in [("created", 99), ("activity", 34), ("seconds", 25), ("target", 12),
                           ("reason", "private"), ("reason", []), ("status", "tracking"), ("port", 9333)]:
            path.write_text(json.dumps(dict(last, **{key: value})))
            self.assertIsNone(self.call()["timer"]["last_blocker"])
        path.write_text("{")
        self.assertIsNone(self.call()["timer"]["last_blocker"])

    def test_unavailable_state_does_not_turn_into_zero(self):
        folder = runtime.state_dir()
        (folder / "turns.sqlite3").write_bytes(b"private")
        out = self.call()
        self.assertFalse(out["tasks"]["known"])
        self.assertEqual(out["timer"]["state"], "unknown")
        self.assertIsNone(out["timer"]["remaining_seconds"])
        self.assertNotIn("private", json.dumps(out))

    def test_large_timeout_agrees_with_watcher(self):
        self.bind()
        with runtime.database() as db:
            db.execute("UPDATE managed_idle SET seconds=?", (str(10**400),))
        self.assertEqual(self.call()["timer"]["remaining_seconds"], 10**400 - 57)

    def test_verification_race_never_reports_ready(self):
        self.identity.side_effect = view.CDPError("private")
        out = self.call()
        self.assertEqual(out["status"], "unverified")
        self.assertNotIn("private", json.dumps(out))
        self.page.assert_not_called()
        self.identity.side_effect = None
        self.listener.side_effect = [self.owner, (17, 987)]
        out = self.call()
        self.assertEqual(out["status"], "changed")
        self.assertIsNone(out["logged_in"])
        self.assertIsNone(out["timer"])

    def test_live_states_only_expose_booleans(self):
        for state, changes in [("loading", dict(loading=True)),
                               ("login_required", dict(logged_in=False)),
                               ("blocked", dict(health=dict(dialog={"text": "private"}))),
                               ("blocked", dict(health=dict(options_panel=True))),
                               ("not_ready", dict(health=dict(error="private"))),
                               ("disconnected", dict(error="private"))]:
            self.page.return_value = dict(dict(cdp_alive=True, desktop_verified=True, usable=False), **changes)
            out = self.call()
            self.assertEqual(out["status"], state)
            self.assertNotIn("private", json.dumps(out))
        self.page.side_effect = OSError("private")
        self.assertEqual(self.call()["status"], "disconnected")

    def test_no_listener_and_matching_helpers(self):
        self.listener.return_value = None
        target = runtime.config_root(create=False).resolve() / "profiles" / "9444"
        directory = "--user-data-dir=" + str(target)
        cmd = Mock()
        with patch.object(view.subprocess, "run", return_value=cmd), \
                patch.object(instances, "_argv", side_effect=lambda line: json.loads(line)):
            for args, status in [([], "offline"), ([directory + "1"], "offline"),
                                 ([directory, "--type=utility"], "residual_helpers"),
                                 (["--user-data-dir", str(target)], "no_listener")]:
                lines = [json.dumps(["app", "--remote-debugging-port=9222"]), json.dumps(["app", *args])]
                cmd.stdout = json.dumps(lines).encode()
                out = self.call()
                self.assertEqual(out["status"], status)
                self.assertNotIn(str(target), json.dumps(out))
            cmd.stdout = b"[null]"
            self.assertEqual(self.call()["status"], "process_check_failed")
        self.page.assert_not_called()
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
