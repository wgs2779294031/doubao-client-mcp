# -*- coding: utf-8 -*-
"""
MCP stdio 协议冒烟测试（有断言，可直接进 CI）

覆盖：initialize 握手与协议版本回显、tools/list 工具清单、tools/call 状态调用。
不依赖豆包客户端是否在运行——`doubao_status` 在客户端关闭时也应正常返回。
失败返回 1。
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable
SERVER = os.path.join(ROOT, "server.py")

EXPECTED_TOOLS = {
    "doubao_ask",
    "doubao_ask_file",
    "doubao_cloud_get",
    "doubao_conversations",
    "doubao_conversation",
    "doubao_messages",
    "doubao_library",
    "doubao_models",
    "doubao_choose",
    "doubao_wait",
    "doubao_status",
    "doubao_launch",
}
REQ_PROTO = "2024-11-05"


def run_session(requests, timeout=90):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [PY, SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env,
    )
    responses = []
    try:
        for req in requests:
            proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()
            out = proc.stdout.readline().decode("utf-8", "replace").strip()
            responses.append(json.loads(out) if out else {"raw": ""})
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:
            proc.kill()
    return responses, proc.stderr.read().decode("utf-8", "replace")


def main():
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": REQ_PROTO, "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1.0"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "doubao_status", "arguments": {}}},
    ]
    resps, err = run_session(reqs)
    by_id = {r.get("id"): r for r in resps}
    failures = []

    init = by_id.get(1, {}).get("result") or {}
    if init.get("serverInfo", {}).get("name") != "doubao-client":
        failures.append(f"initialize 未返回 serverInfo: {init}")
    if init.get("protocolVersion") != REQ_PROTO:
        failures.append(f"协议版本未回显，实际={init.get('protocolVersion')}")
    print(f"[initialize]   serverInfo={init.get('serverInfo')} "
          f"protocolVersion={init.get('protocolVersion')}")

    tools = (by_id.get(2, {}).get("result") or {}).get("tools") or []
    names = {t.get("name") for t in tools}
    if names != EXPECTED_TOOLS:
        failures.append(f"工具清单不符，实际={sorted(names)}")
    for t in tools:
        schema = t.get("inputSchema") or {}
        if schema.get("type") != "object":
            failures.append(f"{t.get('name')} 缺少 object 类型 inputSchema")
    print(f"[tools/list]   {len(tools)} 个工具: {sorted(names)}")

    res3 = by_id.get(3, {}).get("result") or {}
    content = res3.get("content") or []
    txt = content[0].get("text", "") if content else ""
    try:
        status = json.loads(txt)
    except Exception:
        status = {}
        failures.append(f"doubao_status 返回不是 JSON: {txt[:120]}")
    if "usable" not in status:
        failures.append("doubao_status 缺少 usable 字段")
    print(f"[doubao_status] usable={status.get('usable')} "
          f"cdp_alive={status.get('cdp_alive')} logged_in={status.get('logged_in')}")

    print()
    if failures:
        print("失败:")
        for f in failures:
            print("  - " + f)
        if err.strip():
            print("server stderr:")
            print(err.strip()[:1000])
        return 1
    print("冒烟测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
