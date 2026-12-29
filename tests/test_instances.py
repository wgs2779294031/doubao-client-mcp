"""Offline instance selection and startup checks. Never open a real client."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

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
        self.spawn.return_value.pid = 17
        for guard in [
            patch.dict(os.environ, DOUBAO_CDP_PORT="9333", DOUBAO_MCP_STATE_DIR=str(self.root),
                       DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0"),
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
            (self.exe, [*self.flags, "--USER-DATA-DIR=elsewhere"]),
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
        with patch.object(ins.time, "monotonic", side_effect=[0, 91]):
            self.assertFalse(ins.launch(isolated=True)["ok"])
        self.spawn.return_value.kill.assert_not_called()
        self.spawn.return_value.terminate.assert_not_called()

    def test_background_forces_private_desktop(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), \
                patch.object(ins, "_unused_profile") as unused, \
                patch.object(ins.desktop, "spawn", return_value=nullcontext(17)) as spawn, \
                patch.object(ins.desktop, "verify") as verify:
            os.environ.pop("DOUBAO_CDP_PORT")
            profile = self.root / "profiles" / "9444"
            flags = ["--remote-debugging-port=9444", f"--user-data-dir={profile}"]
            owner = (17, self.exe, flags)
            self.listener.side_effect = [None, None, owner, owner]
            result = ins.launch()
            self.assertTrue(result["ok"] and result["isolated"] and result["desktop_verified"])
            self.assertEqual((result["port"], result["desktop"]), (9444, "background"))
            unused.assert_called_once_with(self.exe, profile)
            spawn.assert_called_once_with([str(self.exe), *flags], 9444)
            self.assertEqual(verify.call_args_list, [call(9444, 17), call(9444, 17)])
            self.ready.assert_called_once_with(9444)
        self.spawn.assert_not_called()

    def test_background_rejects_foreground_even_with_same_flags(self):
        self.listener.return_value = self.owner
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), \
                patch.object(ins.desktop, "spawn") as spawn, \
                patch.object(ins.desktop, "verify", side_effect=ins.CDPError("foreground")):
            result = ins.launch()
            self.assertFalse(result["ok"])
            self.assertIn("foreground", result["error"])
            with self.assertRaises(ins.CDPError):
                ins.verify_instance()
            spawn.assert_not_called()
        self.spawn.assert_not_called()
        self.ready.assert_not_called()

    def test_background_cannot_adopt_another_process(self):
        self.listener.side_effect = [None, None, self.owner]
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), \
                patch.object(ins, "_unused_profile"), \
                patch.object(ins.desktop, "spawn", return_value=nullcontext(42)), \
                patch.object(ins.desktop, "verify") as verify:
            self.assertFalse(ins.launch()["ok"])
            verify.assert_not_called()
        self.ready.assert_not_called()
        self.spawn.assert_not_called()

    def test_background_rechecks_after_cdp(self):
        self.listener.return_value = self.owner
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), \
                patch.object(ins.desktop, "verify", side_effect=[None, ins.CDPError("now active")]):
            self.assertFalse(ins.launch()["ok"])
        self.ready.assert_called_once_with(9333)
        self.spawn.assert_not_called()

    def test_background_refuses_busy_profile_without_listener(self):
        exe = self.root / "Doubao.exe"
        exe.touch()
        row = {"exe": str(exe), "command": "synthetic"}
        with patch.dict(os.environ, DOUBAO_DESKTOP="background", SystemRoot="fixture"), \
                patch.object(ins.subprocess, "run") as run, \
                patch.object(ins, "_argv") as argv, patch.object(ins.desktop, "spawn") as spawn:
            run.return_value.stdout = json.dumps([row]).encode()
            for flags in ([self.flags[1]], ["--user-data-dir", str(self.profile)]):
                argv.return_value = [str(exe), *flags]
                result = ins.launch(executable=exe)
                self.assertFalse(result["ok"])
                self.assertIn("正在使用", result["error"])
            spawn.assert_not_called()
        self.spawn.assert_not_called()
        self.ready.assert_not_called()

    def test_shared_update_does_not_interrupt_a_running_client(self):
        exe = self.root / "app" / "Doubao.exe"
        exe.parent.mkdir()
        exe.touch()
        self.profile.mkdir(parents=True)
        marker = self.profile / "saman_update_info"
        other = {"exe": str(exe), "command": "main"}
        with patch.dict(os.environ, SystemRoot="fixture"), \
                patch.object(ins.subprocess, "run") as run, \
                patch.object(ins, "_argv", return_value=[str(exe)]), \
                patch.object(ins.desktop, "spawn") as spawn:
            run.return_value.stdout = json.dumps([other]).encode()
            for mode in ("background", "interactive"):
                with patch.dict(os.environ, DOUBAO_DESKTOP=mode):
                    for raw in (b'{"vulcan_update_is_running":true}',
                                b'{"vulcan_update_latest_version_install_path":"private"}',
                                b'{"vulcan_update_installed_latest_version":"new"}',
                                b'{', b'[]', b' ' * 65536 + b'{}'):
                        marker.write_bytes(raw)
                        result = ins.launch(isolated=True, executable=exe)
                        self.assertFalse(result["ok"])
                        self.assertIn("更新", result["error"])
                        self.assertNotIn("private", result["error"])
            spawn.assert_not_called()
            self.spawn.assert_not_called()
            self.ready.assert_not_called()
            # Existing verified instances can be reused without starting another client.
            self.listener.return_value = (17, exe, self.flags)
            self.assertFalse(ins.launch(isolated=True, executable=exe)["started"])
            run.return_value.stdout = b"[]"
            ins._unused_profile(exe, self.profile)
        marker.write_text('{"vulcan_update_is_running":false}', encoding="utf-8")
        self.assertFalse(ins._update_pending(exe, self.profile))
        staged = self.root / "update" / "Doubao.exe"
        staged.parent.mkdir()
        staged.touch()
        os.utime(exe, (1000000000, 1000000000))
        os.utime(staged, (1000000060, 1000000060))
        self.assertTrue(ins._update_pending(exe, self.profile))
        os.utime(staged, (999999940, 999999940))
        self.assertFalse(ins._update_pending(exe, self.profile))

    def test_manifest_version_takes_precedence_over_timestamp(self):
        exe = self.root / "app" / "Doubao.exe"
        staged = self.root / "update" / "Doubao.exe"
        for image in (exe, staged):
            image.parent.mkdir()
            image.touch()
        os.utime(exe, (1000000000, 1000000000))
        (exe.parent / "manifest.json").write_bytes(b'{"version":"2.43.9"}')
        manifest = staged.parent / "manifest.json"
        self.assertTrue(ins._update_pending(exe, self.profile))  # one side missing
        for version, age, blocked in (("2.43.10", -60, True), ("2.43.8", 60, False),
                                      ("2.43.9.0", 60, True), ("2.43.9", -60, False),
                                      ("unknown", -60, True), (None, -60, True)):
            with self.subTest(version=version):
                manifest.write_bytes(json.dumps({"version": version}).encode())
                os.utime(staged, (1000000000, 1000000000 + age))
                self.assertEqual(ins._update_pending(exe, self.profile), blocked)

    def test_unknown_update_record_and_redirects(self):
        self.profile.mkdir(parents=True)
        marker = self.profile / "saman_update_info"
        for obj in ({}, {"new_schema": True}, {"vulcan_update_is_running": None},
                    {"vulcan_update_is_running": 0},
                    {"vulcan_update_latest_version_install_path": []}):
            marker.write_bytes(json.dumps(obj).encode())
            self.assertTrue(ins._update_pending(self.exe, self.profile))
        marker.write_bytes(b'{"vulcan_update_is_running":false,"vulcan_update_release_note":"old"}')
        self.assertFalse(ins._update_pending(self.exe, self.profile))
        app = self.root / "app" / "Doubao.exe"
        staged = self.root / "update"
        staged.mkdir()
        (staged / "Doubao.exe").touch()
        original = Path.lstat
        for redirected in (marker, staged, staged / "Doubao.exe", staged / "manifest.json"):
            def info(path):
                if path == redirected:
                    return Mock(st_mode=0o100644, st_file_attributes=0x400)
                return original(path)
            with patch.object(Path, "lstat", info), patch.object(Path, "open") as opened:
                self.assertTrue(ins._update_pending(self.exe if redirected == marker else app, self.profile))
                opened.assert_not_called()

    def test_active_updater_and_competing_startup(self):
        exe = self.root / "Application" / "app" / "Doubao.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        local = self.root / "local"
        with patch.dict(os.environ, DOUBAO_DESKTOP="background", SystemRoot="fixture",
                        LOCALAPPDATA=str(local)), patch.object(ins.subprocess, "run") as run, \
                patch.object(ins, "_argv") as argv, patch.object(ins.desktop, "spawn") as spawn:
            for folder in (exe.parent.parent, exe.parent.parent / "update",
                           self.profile / "update_data", local / "Doubao" / "User Data" / "update_data"):
                run.return_value.stdout = json.dumps([{"updater": str(folder / "update.exe")}]).encode()
                result = ins.launch(executable=exe)
                self.assertFalse(result["ok"])
                self.assertIn("更新程序", result["error"])
            argv.assert_not_called()
            junction = local / "Doubao" / "User Data"
            redirected = self.root / "redirected"
            original = Path.resolve
            def resolve(path):
                return redirected if path == junction else original(path)
            with patch.object(Path, "resolve", resolve):
                for folder in (redirected, self.root / "other"):
                    updater = folder / "update_data" / "update.exe"
                    run.return_value.stdout = json.dumps([{"updater": str(updater)}]).encode()
                    if folder == redirected:
                        with self.assertRaisesRegex(ins.CDPError, "更新程序"):
                            ins._unused_profile(exe, self.profile)
                    else:
                        ins._unused_profile(exe, self.profile)
            run.return_value.stdout = json.dumps([{"updater": str(self.root / "Application2" / "update.exe")}]).encode()
            ins._unused_profile(exe, self.profile)
            run.return_value.stdout = json.dumps([{"exe": str(exe), "command": "fixture"}]).encode()
            for args in (["--remote-debugging-port=9333"], ["--remote-debugging-port", "9333"]):
                argv.return_value = [str(exe), *args]
                self.assertIn("调试端口", ins.launch(executable=exe)["error"])
            run.return_value.stdout = b"[]"
            self.listener.side_effect = [None, self.owner]
            self.assertIn("端口发生变化", ins.launch(executable=exe)["error"])
            self.listener.side_effect = None
            def swap(*args, **kwargs):
                os.utime(exe, (1000000000, 1000000000))
                return Mock(stdout=b"[]")
            run.side_effect = swap
            self.assertIn("程序发生变化", ins.launch(executable=exe)["error"])
            spawn.assert_not_called()
            self.spawn.assert_not_called()
            self.ready.assert_not_called()

    def test_background_no_fallback(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background"), \
                patch.object(ins, "_unused_profile"), \
                patch.object(ins.desktop, "spawn", side_effect=ins.CDPError("denied")) as spawn:
            for args in ({"port": 9222}, {"port": 9444}, {"isolated": False}):
                self.assertFalse(ins.launch(**args)["ok"])
            with patch.object(ins.sys, "platform", "linux"):
                self.assertFalse(ins.launch()["ok"])
            self.listener.assert_not_called()
            self.assertEqual(ins.launch()["error"], "denied")
            spawn.assert_called_once()
        self.ready.assert_not_called()
        self.spawn.assert_not_called()

    def test_invalid_environment(self):
        for settings in (dict(DOUBAO_DESKTOP="bad"), dict(DOUBAO_ISOLATED="invalid"),
                         dict(DOUBAO_DESKTOP="background", DOUBAO_CDP_PORT="9222"),
                         dict(DOUBAO_ISOLATED="true", DOUBAO_CDP_PORT="9222")):
            with patch.dict(os.environ, **settings):
                self.assertFalse(ins.launch()["ok"])
        self.listener.assert_not_called()
        self.spawn.assert_not_called()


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
        with patch.object(ins.win_listener, "identity", return_value=None) as identity, \
                patch.object(ins, "_command") as command:
            self.assertIsNone(ins._listener(9333))
            command.assert_not_called()
            identity.side_effect = OSError("unknown owner")
            with self.assertRaises(ins.CDPError):
                ins._listener(9333)
            identity.side_effect = None
            identity.return_value = (17, 100)
            command.side_effect = subprocess.TimeoutExpired("probe", 10)
            with self.assertRaises(ins.CDPError):
                ins._listener(9333)

    def test_listener_changed_while_reading_command(self):
        owner = (17, 100)
        for after in (None, (18, 100), (17, 101)):
            with patch.object(ins.win_listener, "identity", side_effect=[owner, after]) as identity, \
                    patch.object(ins, "_command", return_value=(Path("Doubao.exe"), ())) as command:
                with self.assertRaises(ins.CDPError):
                    ins._listener(9333)
                self.assertEqual(identity.call_args_list, [call(9333), call(9333)])
                command.assert_called_once_with(*owner)

    def test_command_cache_scoped_to_process_lifetime(self):
        ins._command.cache_clear()
        self.addCleanup(ins._command.cache_clear)
        with patch.dict(os.environ, SystemRoot="fixture"), patch.object(ins.subprocess, "run") as run, \
                patch.object(ins, "_argv", side_effect=lambda text: text.split()), \
                patch.object(ins.win_listener, "identity") as identity:
            identity.return_value = (17, 100)
            def row(port):
                return json.dumps(dict(exe="Doubao.exe", command=f"Doubao.exe --remote-debugging-port={port}")).encode()
            run.return_value.stdout = row(9333)
            first = ins._listener(9333)
            self.assertEqual(first, (17, Path("Doubao.exe"), ("--remote-debugging-port=9333",)))
            self.assertEqual(ins._listener(9333), first)
            self.assertEqual(run.call_count, 1)
            identity.return_value = (17, 101)
            run.return_value.stdout = row(9444)
            self.assertEqual(ins._listener(9444)[2], ("--remote-debugging-port=9444",))
            self.assertEqual(run.call_count, 2)
            self.assertEqual(identity.call_count, 6)
            for raw in (b"invalid", b"{}", b'{"exe":null,"command":null}'):
                run.return_value.stdout = raw
                identity.return_value = (18, 102)
                with self.assertRaises(ins.CDPError):
                    ins._listener(9333)

    @unittest.skipUnless(sys.platform == "win32", "Windows argv")
    def test_windows_quoting(self):
        args = ["模拟 客户端.exe", "--remote-debugging-port=9333", "--user-data-dir=带 空格"]
        self.assertEqual(ins._argv(subprocess.list2cmdline(args)), args)


if __name__ == "__main__":
    unittest.main()
