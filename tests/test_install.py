"""安装自检回归，文件、依赖安装与 CDP 均不接触真实环境。"""
import io
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
from doubao_client_mcp import cdp_client


class InstallTests(unittest.TestCase):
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
            install.main()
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


if __name__ == "__main__":
    unittest.main()
