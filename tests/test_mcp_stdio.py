"""真实 stdio 子进程冒烟，使用未注册的工具名，不访问豆包。"""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOLS = {
    "doubao_ask", "doubao_ask_file", "doubao_cloud_get", "doubao_conversations",
    "doubao_conversation", "doubao_messages", "doubao_library", "doubao_models",
    "doubao_choose", "doubao_wait", "doubao_status", "doubao_launch",
    "doubao_tasks", "doubao_task", "doubao_batch", "doubao_compare", "doubao_collect",
    "doubao_sources", "doubao_media", "doubao_cloud_cache_clear", "doubao_search",
    "doubao_export", "doubao_usage", "doubao_capabilities", "doubao_doctor",
    "doubao_resume", "doubao_route", "doubao_queue", "doubao_research",
    "doubao_panel", "doubao_assets", "doubao_cloud_run", "doubao_background_status", "doubao_smart",
}
REQ_PROTO = "2024-11-05"


def smoke(command, cwd, env):
    env = dict(env, PYTHONUTF8="0")
    env.pop("PYTHONIOENCODING", None)
    request_id = "中文握手🔍"
    requests = [
        {"jsonrpc": "2.0", "id": request_id, "method": "initialize",
         "params": {"protocolVersion": REQ_PROTO, "capabilities": {},
                    "clientInfo": {"name": "离线自检", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "__offline_missing__", "arguments": {}}},
    ]
    payload = "".join(json.dumps(req, ensure_ascii=False) + "\n" for req in requests)
    proc = subprocess.run(command, cwd=cwd, env=env, input=payload.encode("utf-8"),
                          capture_output=True, timeout=30)
    stderr = proc.stderr.decode("utf-8", "replace")
    assert proc.returncode == 0, stderr
    responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines()]
    by_id = {r["id"]: r for r in responses}
    assert len(responses) == 3 and set(by_id) == {request_id, 2, 3}, (list(by_id), stderr)
    init = by_id[request_id]["result"]
    assert init["serverInfo"]["name"] == "doubao-client"
    assert init["protocolVersion"] == REQ_PROTO
    tools = by_id[2]["result"]["tools"]
    names = {t["name"] for t in tools}
    assert EXPECTED_TOOLS <= names, EXPECTED_TOOLS - names
    assert len(names) == len(tools), "重复工具名"
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    assert by_id[3]["result"]["isError"] is True, by_id[3]
    print(f"stdio OK: {init['serverInfo']}, {len(names)} tools")
    return init["serverInfo"]["version"], tools


def source_smoke(env=os.environ):
    return smoke([sys.executable, str(ROOT / "server.py")], ROOT, env)


if __name__ == "__main__":
    source_smoke()
