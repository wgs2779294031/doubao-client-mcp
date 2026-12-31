"""安装自检回归，文件、依赖安装与 CDP 均不接触真实环境。"""
import io
import os
import subprocess
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
from doubao_client_mcp import cdp_client


class InstallTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("DOUBAO_CDP_PORT", "DOUBAO_ISOLATED", "DOUBAO_DESKTOP", "DOUBAO_MCP_STATE_DIR"):
            os.environ.pop(key, None)

    def test_install(self):
        output = io.StringIO()
        writer = mock_open()
        with patch.object(cdp_client, "_CANDIDATES", ["missing", "fake.exe"]), \
                patch.object(install.os.path, "exists", side_effect=lambda p: p == "fake.exe"), \
                patch.object(cdp_client, "DoubaoCDP") as client, \
                patch.object(install.subprocess, "run", side_effect=AssertionError("pip")), \
                patch("builtins.open", writer), redirect_stdout(output):
            client.return_value.status.return_value = {
                "cdp_alive": True, "port": 9222, "has_input": True, "logged_in": True,
            }
            install.main([])
        self.assertIn("全部就绪", output.getvalue())
        client.return_value.status.assert_called_once_with()
        writer.assert_called_once_with(install.TARGET_MCP, "x", encoding="utf-8")
        config = json.loads("".join(c.args[0] for c in writer().write.call_args_list))
        server = config["mcpServers"]["doubao-client"]
        self.assertEqual(server["command"], sys.executable)
        self.assertEqual(server["args"], [str(Path(install.HERE) / "server.py")])

    def test_preserve_existing_config(self):
        output = io.StringIO()
        with patch("builtins.open", side_effect=FileExistsError) as writer, redirect_stdout(output):
            install.write_mcp()
        writer.assert_called_once_with(install.TARGET_MCP, "x", encoding="utf-8")
        self.assertIn("已保留已有配置", output.getvalue())

    def test_dependency_version_and_import(self):
        with patch("importlib.metadata.version", return_value="1.7.9"):
            self.assertFalse(install._dependency_ready())
        with patch("importlib.metadata.version", return_value="1.8.0"):
            self.assertTrue(install._dependency_ready())
            with patch.dict(sys.modules, {"websocket": None}):
                self.assertFalse(install._dependency_ready())
        with patch.object(install, "_dependency_ready", side_effect=[False, False]), \
                patch.object(install.subprocess, "run") as pip, redirect_stdout(io.StringIO()):
            pip.return_value.returncode = 0
            pip.return_value.stderr = ""
            self.assertFalse(install.check_deps())
            self.assertEqual(pip.call_args.args[0], [sys.executable, "-m", "pip", "install",
                                                      "--quiet", "websocket-client>=1.8.0"])
            self.assertEqual(pip.call_args.kwargs["creationflags"], install.NO_WINDOW)

    def printed(self, *argv):
        output = io.StringIO()
        with patch("builtins.open", side_effect=AssertionError("write")), \
                patch.object(install, "check_deps", side_effect=AssertionError("pip")), \
                patch.object(install, "check_cdp", side_effect=AssertionError("CDP")), \
                redirect_stdout(output):
            install.main(["--print-config", *argv])
        return json.loads(output.getvalue())["mcpServers"]["doubao-client"]

    def test_source_paths(self):
        # -S 验证仅打印配置时完全不需要第三方依赖。
        script = Path(install.HERE) / "install.py"
        result = subprocess.run([sys.executable, "-B", "-S", str(script), "--print-config"],
                                cwd=script.parent.parent, capture_output=True, check=True, timeout=10,
                                creationflags=install.NO_WINDOW)
        self.assertFalse(result.stderr)
        server = json.loads(result.stdout)["mcpServers"]["doubao-client"]
        self.assertEqual(server["args"], [str(script.parent / "server.py")])
        self.assertEqual(server["cwd"], install.HERE)

    def test_background_without_packages(self):
        script = Path(install.HERE) / "install.py"
        result = subprocess.run([sys.executable, "-B", "-S", str(script), "--print-config",
                                 "--background-desktop"], cwd=script.parent.parent,
                                capture_output=True, check=True, timeout=10, creationflags=install.NO_WINDOW)
        self.assertFalse(result.stderr)
        server = json.loads(result.stdout)["mcpServers"]["doubao-client"]
        self.assertEqual(server["args"], [str(script.parent / "server.py"), "--background-desktop"])
        env = server["env"]
        self.assertEqual(env, dict(DOUBAO_ISOLATED="1", DOUBAO_DESKTOP="background",
                                   DOUBAO_CDP_PORT="9444"))

    def test_background_overrides_and_environment(self):
        for value in ("True", " on ", "YES"):
            with patch.dict(os.environ, DOUBAO_ISOLATED=value):
                self.assertEqual(self.printed()["env"]["DOUBAO_CDP_PORT"], "9333")
        with patch.dict(os.environ, DOUBAO_ISOLATED="false", DOUBAO_DESKTOP="Background",
                        DOUBAO_CDP_PORT="9555"):
            self.assertEqual(self.printed()["env"], dict(DOUBAO_CDP_PORT="9555",
                             DOUBAO_ISOLATED="1", DOUBAO_DESKTOP="background"))
            self.assertEqual(self.printed("--port", "9556")["env"]["DOUBAO_CDP_PORT"], "9556")
        with patch.object(install.shutil, "which", return_value=sys.executable):
            cfg = self.printed("--installed", "--background-desktop", "--port", "9557")
            self.assertEqual(cfg["command"], sys.executable)
            self.assertEqual(cfg["args"], ["--background-desktop"])
            self.assertEqual(cfg["env"]["DOUBAO_CDP_PORT"], "9557")

    def test_background_keeps_dedicated_data_path(self):
        with patch.dict(os.environ, DOUBAO_MCP_STATE_DIR="专用目录"):
            cfg = self.printed("--background-desktop")
            self.assertEqual(cfg["env"]["DOUBAO_MCP_STATE_DIR"], os.path.abspath("专用目录"))
        old = json.dumps({"mcpServers": {"doubao-client": cfg}})
        with patch("builtins.open", mock_open(read_data=old)), \
                patch.object(install.subprocess, "run") as child, redirect_stdout(io.StringIO()):
            self.assertFalse(install._check_config(install.build_config(background_desktop=True), False))
            child.assert_not_called()

    def test_managed_configuration(self):
        cfg = self.printed("--managed-background", "--idle-seconds", "120", "--port", "9445")
        self.assertEqual(cfg["args"][1:], ["--managed-background", "--idle-seconds", "120"])
        self.assertEqual(cfg["env"], dict(DOUBAO_ISOLATED="1", DOUBAO_DESKTOP="background",
                                         DOUBAO_CDP_PORT="9445"))
        with patch.object(install.shutil, "which", return_value=sys.executable):
            self.assertEqual(self.printed("--installed", "--managed-background")["args"],
                             ["--managed-background"])
        for options in (["--managed-background", "--port", "9222"], ["--idle-seconds", "120"],
                        ["--managed-background", "--idle-seconds", "0"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                self.printed(*options)

    def test_preserved_config_must_match_managed_mode_and_timeout(self):
        cfg = install.build_config(managed_background=True, idle_seconds=90)
        prior = cfg["mcpServers"]["doubao-client"]
        for args in (["--background-desktop"], ["--managed-background", "--idle-seconds"],
                     ["--managed-background", "--idle-seconds=80"], ["--managed-background"]):
            old = json.dumps({"mcpServers": {"doubao-client": dict(prior, args=args)}})
            with patch("builtins.open", mock_open(read_data=old)), patch.object(install.subprocess, "run") as run, \
                    redirect_stdout(io.StringIO()):
                self.assertFalse(install._check_config(cfg, False))
                run.assert_not_called()

    def test_invalid_background(self):
        for env, args in [({}, ["--background-desktop", "--port", "9222"]),
                          ({"DOUBAO_CDP_PORT": "9222"}, ["--background-desktop"]),
                          ({"DOUBAO_DESKTOP": "background"}, ["--port", "09222"]),
                          ({"DOUBAO_ISOLATED": "maybe"}, []),
                          ({"DOUBAO_DESKTOP": "backgrond"}, []),
                          ({}, ["--port", "9_444"])]:
            with patch.dict(os.environ, env), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.printed(*args)

    def test_background_check_uses_child_environment(self):
        output = io.StringIO()
        before = dict(os.environ)
        with patch.object(install, "check_deps", return_value=True), \
                patch.object(install, "check_client", return_value="fake.exe"), \
                patch.object(install, "write_mcp", return_value=True) as writer, \
                patch.object(install.subprocess, "run") as child, \
                patch.object(cdp_client, "DoubaoCDP") as client, redirect_stdout(output):
            child.return_value.returncode = 1
            child.return_value.stdout = ""
            install.main(["--background-desktop"])
        child.assert_called_once()
        self.assertEqual(child.call_args.kwargs["creationflags"], install.NO_WINDOW)
        client.assert_not_called()
        cfg = writer.call_args.kwargs["config"]["mcpServers"]["doubao-client"]
        self.assertEqual(child.call_args.kwargs["env"], {**before, **cfg["env"]})
        self.assertEqual(dict(os.environ), before)
        self.assertIn("& '" + sys.executable.replace("'", "''") + "' '"
                      + str(Path(install.HERE) / "server.py").replace("'", "''") + "' --login",
                      output.getvalue())
        self.assertIn("$env:DOUBAO_CDP_PORT = '9444'", output.getvalue())
        self.assertNotIn("全部就绪", output.getvalue())

    def test_login_hint_quotes_powershell_paths(self):
        output = io.StringIO()
        with patch.object(install, "HERE", "O'Brien tools"), \
                patch.object(sys, "executable", "O'Brien Python.exe"), redirect_stdout(output):
            install._login_hint({"DOUBAO_MCP_STATE_DIR": "O'Brien state"})
        self.assertIn("$env:DOUBAO_MCP_STATE_DIR = 'O''Brien state'", output.getvalue())
        script = os.path.join("O''Brien tools", "server.py")
        self.assertIn(f"& 'O''Brien Python.exe' '{script}' --login", output.getvalue())

    def test_existing_background_args_never_probe_main(self):
        for args in (["--background-desktop"], ["server.py", "--background-desktop"],
                     ["--login"], ["--stop-background"], "--background-desktop", [None]):
            old = json.dumps({"mcpServers": {"doubao-client": {"args": args}}})
            with self.subTest(args=args), patch("builtins.open", mock_open(read_data=old)), \
                    patch.object(install, "check_cdp") as check, \
                    patch.object(install.subprocess, "run") as child, redirect_stdout(io.StringIO()):
                self.assertFalse(install._check_config(install.build_config(), False))
                check.assert_not_called()
                child.assert_not_called()

    def test_existing_background_env_with_or_without_flag(self):
        cfg = install.build_config(background_desktop=True)
        for args in ([], ["--background-desktop"]):
            entry = dict(cfg["mcpServers"]["doubao-client"], args=args)
            old = json.dumps({"mcpServers": {"doubao-client": entry}})
            with self.subTest(args=args), patch("builtins.open", mock_open(read_data=old)), \
                    patch.object(install.subprocess, "run") as child, \
                    patch.object(install, "check_cdp") as check, redirect_stdout(io.StringIO()):
                child.return_value.returncode = 0
                child.return_value.stdout = ""
                self.assertTrue(install._check_config(cfg, False))
                check.assert_not_called()
                self.assertEqual(child.call_args.kwargs["env"]["DOUBAO_DESKTOP"], "background")
                self.assertEqual(child.call_args.kwargs["env"]["DOUBAO_CDP_PORT"], "9444")

    def test_background_check_refuses_unverified_desktop(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1",
                        DOUBAO_CDP_PORT="9444"), redirect_stdout(io.StringIO()), \
                patch("doubao_client_mcp.instances._owner", return_value=123) as owner, \
                patch("doubao_client_mcp.instances._target", return_value=()), \
                patch("doubao_client_mcp.instances.desktop.verify", side_effect=RuntimeError) as verify, \
                patch.object(cdp_client, "DoubaoCDP") as client:
            self.assertFalse(install.check_cdp(9222))
            self.assertFalse(install.check_cdp(9555))
            owner.assert_not_called()
            self.assertFalse(install.check_cdp(9444))
            verify.assert_called_once_with(9444, 123)
            client.assert_not_called()

    def test_child_rechecks_mode(self):
        with patch.dict(os.environ, DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="1",
                        DOUBAO_CDP_PORT="9444"), redirect_stdout(io.StringIO()), \
                patch.object(install, "check_cdp", return_value=True) as check:
            self.assertFalse(install._check_isolated(9444, True))
            check.assert_not_called()
            with patch.dict(os.environ, DOUBAO_DESKTOP="background"):
                self.assertTrue(install._check_isolated(9444, True))
                check.assert_called_once_with(9444, isolated=True)

    def test_mismatched_existing_config_never_connects(self):
        old = json.dumps(install.build_config())
        cfg = install.build_config(background_desktop=True)
        with patch("builtins.open", mock_open(read_data=old)), \
                patch.object(install.subprocess, "run") as child, \
                patch.object(cdp_client, "DoubaoCDP") as client, redirect_stdout(io.StringIO()):
            self.assertFalse(install._check_config(cfg, False))
        child.assert_not_called()
        client.assert_not_called()

    def test_installed_entry(self):
        exe = str(Path(install.HERE) / "模拟 命令.exe")
        with patch.object(install.shutil, "which", return_value=exe) as lookup:
            server = self.printed("--installed", "--port", "9456", "--isolated")
            lookup.assert_called_once_with("doubao-client-mcp")
            self.assertEqual(server, dict(type="stdio", command=exe, args=[],
                             env={"DOUBAO_CDP_PORT": "9456", "DOUBAO_ISOLATED": "1"}))
            self.printed("--installed", exe)
            lookup.assert_called_with(exe)

    def test_ports(self):
        self.assertEqual(self.printed("--isolated")["env"]["DOUBAO_CDP_PORT"], "9333")
        with patch.dict(os.environ, DOUBAO_CDP_PORT="9555", DOUBAO_ISOLATED="1"):
            self.assertEqual(self.printed()["env"]["DOUBAO_CDP_PORT"], "9555")
            self.assertEqual(self.printed("--port", "9444")["env"]["DOUBAO_ISOLATED"], "1")

    def test_invalid_parameters(self):
        for argv in (["--port", "0"], ["--port", "65536"], ["--isolated", "--port", "9222"],
                     ["--installed"]):
            with patch.object(install.shutil, "which", return_value=None), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.printed(*argv)

    def test_verify_isolated_before_cdp(self):
        with patch("doubao_client_mcp.instances.verify_instance", side_effect=RuntimeError), \
                patch.object(cdp_client, "DoubaoCDP") as client, redirect_stdout(io.StringIO()):
            self.assertFalse(install.check_cdp(9333, True))
            client.assert_not_called()

    def test_selected_port_and_health(self):
        with patch.object(cdp_client, "DoubaoCDP") as client, redirect_stdout(io.StringIO()):
            client.return_value.status.return_value = {
                "cdp_alive": True, "port": 9444, "has_input": True, "logged_in": True,
                "health": {"missing_required": ["input_box"]},
            }
            self.assertFalse(install.check_cdp(9444))
            client.assert_called_once_with(port=9444)


if __name__ == "__main__":
    unittest.main()
