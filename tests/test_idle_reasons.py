"""Offline refusal reports. No real client, desktop, watcher or shutdown."""
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import idle, lifecycle as life, managed as m

PORT = 9548
OWNER = (81, 134_012_345_678_901_237)
PRIVATE = "C:/private/dialog/draft/草稿/更新"


class IdleReasons(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        root = enter(tempfile.TemporaryDirectory())
        enter(patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=root, DOUBAO_MCP_LOCK_DIR=root,
                         DOUBAO_DESKTOP="background", DOUBAO_CDP_PORT=str(PORT), DOUBAO_ISOLATED="1"))
        self.path = Path(root) / "background" / ("managed-%d.json" % PORT)
        enter(patch.object(idle, "sys", platform="win32"))
        self.clock = enter(patch.object(idle, "monotonic", return_value=100.))
        enter(patch.object(m.time, "monotonic", self.clock))
        enter(patch.object(m, "running", return_value=True))
        enter(patch.object(m.instances, "verified_identity", return_value=OWNER))
        enter(patch.object(m.win_listener, "identity", return_value=OWNER))
        enter(patch.object(m.instances, "_target", return_value=("exe", "profile")))
        self.update = enter(patch.object(m.instances, "check_update_safe"))
        self.pending = enter(patch.object(life.jobs, "has_unfinished", return_value=False))
        enter(patch.object(m.win_listener, "watch_exit", return_value=nullcontext(Mock(return_value=False))))
        enter(patch.object(life.desktop, "on_desktop", side_effect=lambda port, fn: fn()))
        enter(patch.object(life.desktop, "ensure_single_window"))
        self.request = Mock(side_effect=AssertionError("unexpected exit"))
        enter(patch.object(life, "_single_client", return_value=nullcontext(self.request)))
        self.db = Mock()
        self.db._local_json.return_value = [dict(type="page", url="doubao://doubao-chat/chat")]
        self.db.blocking_dialog.return_value = self.db.choices.return_value = None
        self.db.task_state.return_value = {}
        self.db.ev.return_value = True
        enter(patch.object(life, "DoubaoCDP", return_value=nullcontext(self.db),
                           _ATTACHED_JS=life.DoubaoCDP._ATTACHED_JS))
        self.assertTrue(idle.record_activity(PORT))
        m.arm(60, PORT)
        self.clock.return_value = 200.

    def blocked(self, reason, status="busy"):
        tick = m._tick(PORT, OWNER, lambda delay: False)
        self.assertEqual(tick, m._Tick(status, 30, 60, reason, 100.))
        self.assertIn(reason, m.BLOCK_REASONS)
        self.assertFalse(m._policy(PORT, OWNER)[2])
        self.request.assert_not_called()

    def test_preflight_before_client_access(self):
        with idle.lease():
            self.blocked("lease", "in_use")
        self.update.assert_not_called()
        self.update.side_effect = idle.CDPError(PRIVATE)
        self.blocked("update")
        self.update.side_effect = None
        self.pending.return_value = True
        self.blocked("pending_tasks")
        self.db._local_json.assert_not_called()

    def test_only_explicit_evidence_identifies_blocker(self):
        for method, value, reason in [
                ("_local_json", [], "page"), ("blocking_dialog", {"text": PRIVATE}, "dialog"),
                ("choices", [PRIVATE], "choices"), ("task_state", {"working": True}, "generating"),
                ("ev", "draft", "draft"), ("ev", "attachment", "attachment"),
                ("ev", PRIVATE, "check_failed"), ("ev", "update", "check_failed"),
                ("ev", {"error": PRIVATE}, "check_failed"), ("ev", 1, "check_failed")]:
            with self.subTest(method=method, reason=reason), patch.object(self.db, method, return_value=value):
                self.blocked(reason)
        self.db.ev.side_effect = idle.CDPError(PRIVATE)
        self.blocked("check_failed")
        self.db.ev.side_effect = OSError(PRIVATE)
        self.blocked("check_failed", "protected")

    def test_reports_refresh_on_new_blocker_or_interval_and_clear_on_success(self):
        seen = []

        def read_report(delay):
            if delay:
                seen.append(json.loads(self.path.read_bytes()))
            return False

        ticks = [m._Tick("busy", 30, 60, why, stamp)
                 for why, stamp in [("draft", 100.), ("dialog", 100.), ("dialog", 125.)]]
        ticks.append(m._Tick("stopped", 30, 60))
        with patch.object(m, "_singleton", return_value=nullcontext(True)), \
                patch.object(m.win_listener, "watch_exit", return_value=nullcontext(read_report)), \
                patch.object(m, "_tick", side_effect=ticks):
            m._worker(PORT, OWNER)
        self.assertEqual([(r["reason"], r["activity"]) for r in seen],
                         [("draft", 100.), ("dialog", 100.), ("dialog", 125.)])
        for report in seen:
            self.assertEqual((report["target"], report["created"]), OWNER)
        stopped = json.loads(self.path.read_bytes())
        self.assertNotIn("reason", stopped)
        self.assertNotIn("activity", stopped)

    def test_untrusted_values_never_appear_in_report(self):
        m._report(PORT, OWNER, "busy", 60, PRIVATE, 100.)
        report = json.loads(self.path.read_bytes())
        self.assertNotIn("reason", report)
        self.assertNotIn("activity", report)
        self.assertNotIn(PRIVATE, str(report))

    def test_uncertain_exit_cannot_be_retried_as_ordinary_refusal(self):
        self.request.side_effect = OSError(PRIVATE)
        first = m._tick(PORT, OWNER, lambda delay: False)
        self.assertEqual(first, m._Tick("protected", 30, 60, "check_failed", 100.))
        self.assertEqual(m._tick(PORT, OWNER, lambda delay: False), m._Tick("attempted", 30, 60))
        self.request.assert_called_once_with()

    @unittest.skipUnless(shutil.which("node"), "optional JavaScript runtime")
    def test_single_read_only_dom_probe(self):
        life._idle(self.db, False)
        self.db.ev.assert_called_once()
        self.assertTrue(self.db.ev.call_args.kwargs["read_only"])
        script = self.db.ev.call_args.args[0]
        fixture = r"""
        const location = {protocol:'doubao:', host:'doubao-chat', pathname:'/chat'};
        function run(state) {
          const box = {
            textContent: state === 'text' ? 'private' : '',
            querySelector: s => s.includes('node-mention') && ['mention','image'].includes(state)
              ? {matches: () => state === 'mention'} : null
          };
          const document = {
            readyState: state === 'loading' ? 'loading' : 'complete',
            querySelector: () => state === 'missing' ? null : box,
            querySelectorAll: s => {
              if (s.includes('break_button') && state === 'working') return [{offsetWidth:17}];
              if (s.includes('attachment_area') && state === 'attached') return [{getClientRects:()=>[1]}];
              if (s.includes('type=file') && state === 'file') return [{files:[1]}];
              if (s.includes('role=dialog') && state === 'modal') return [{offsetWidth:1}];
              return [];
            }
          };
          return __PROBE__;
        }
        console.log(JSON.stringify(['empty','loading','missing','text','mention','image','attached',
                                    'file','modal','working'].map(run)));
        """
        result = subprocess.run([shutil.which("node"), "-"], input=fixture.replace("__PROBE__", script),
                                encoding="utf-8", capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout), [True, "page", "page", "draft", "draft", "attachment",
                                                     "attachment", "attachment", "dialog", "generating"])


if __name__ == "__main__":
    unittest.main()
