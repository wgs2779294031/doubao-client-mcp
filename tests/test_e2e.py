# -*- coding: utf-8 -*-
"""
端到端测试：通过 MCP 协议真实调用 doubao_ask / doubao_ask_file。

**会真的往豆包客户端发消息、消耗额度**，所以默认不跑。
显式开启：

    $env:DOUBAO_E2E=1
    python tests/test_e2e.py

可选：DOUBAO_TEST_DIR 指定要读的目录（默认桌面）。
失败返回 1；未开启时跳过并返回 0。
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable
SERVER = os.path.join(ROOT, "server.py")
TEST_DIR = os.environ.get("DOUBAO_TEST_DIR") or os.path.join(os.path.expanduser("~"), "Desktop")


def call_tool(name, args, timeout=600):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env,
    )
    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "e2e", "version": "1"}}}
        proc.stdin.write((json.dumps(init) + "\n").encode())
        proc.stdin.flush()
        proc.stdout.readline()

        req = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": name, "arguments": args}}
        proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        line = proc.stdout.readline().decode("utf-8", "replace").strip()
        if not line:
            return {"ok": False, "error": "无响应"}
        res = json.loads(line).get("result") or {}
        content = res.get("content") or []
        txt = content[0].get("text", "") if content else ""
        try:
            return json.loads(txt)
        except Exception:
            return {"ok": res.get("isError") is False, "raw": txt}
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:
            proc.kill()


def main():
    if os.environ.get("DOUBAO_E2E") != "1":
        print("已跳过：设置 DOUBAO_E2E=1 才会真的发消息（会消耗豆包额度）")
        return 0

    failures = []

    print("=" * 74)
    print("端到端测试 1：doubao_ask")
    print("=" * 74)
    r1 = call_tool("doubao_ask", {"question": "只回复两个字：收到", "timeout": 120})
    if not r1.get("ok") or not (r1.get("answer") or "").strip():
        failures.append(f"doubao_ask 失败: {r1.get('error') or r1}")
        print("FAIL:", r1.get("error") or r1)
    else:
        print("OK:", r1.get("answer", "")[:200])

    print()
    print("=" * 74)
    print("端到端测试 2：doubao_ask_file（读真实目录）")
    print("=" * 74)
    if not os.path.isdir(TEST_DIR):
        print(f"跳过：目录不存在 {TEST_DIR}")
    else:
        r2 = call_tool("doubao_ask_file", {
            "question": "这个目录里有几个文件？用一句话概括它们的类型。",
            "path": TEST_DIR,
            "timeout": 600,
        }, timeout=660)
        if not r2.get("ok") or not (r2.get("answer") or "").strip():
            failures.append(f"doubao_ask_file 失败: {r2.get('error') or r2}")
            print("FAIL:", r2.get("error") or r2)
        else:
            print("OK:", r2.get("answer", "")[:400])

    print()
    if failures:
        for f in failures:
            print("  - " + f)
        return 1
    print("端到端测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
