"""Opt in with DOUBAO_E2E=1. Sends two synthetic samples and may use account credits.

Set DOUBAO_TEST_DIR to choose the parent of the temporary fixture directory.
The second sample is attached in background mode, or read by path in interactive mode.
No user documents are enumerated.
"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def call_tool(name, args, timeout=180):
    # Send through the real stdio interface, including its normal handshake.
    messages = [
        dict(jsonrpc="2.0", id=1, method="initialize", params={
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "local-e2e", "version": "2"}}),
        dict(jsonrpc="2.0", method="notifications/initialized"),
        dict(jsonrpc="2.0", id=2, method="tools/call", params={"name": name, "arguments": args}),
    ]
    raw = "".join(json.dumps(msg, ensure_ascii=False) + "\n" for msg in messages)
    result = subprocess.run([sys.executable, str(ROOT / "server.py")], cwd=ROOT,
                            input=raw.encode("utf-8"), capture_output=True, timeout=timeout, check=True)
    replies = {obj["id"]: obj for obj in map(json.loads, result.stdout.splitlines()) if "id" in obj}
    result = replies[2]["result"]
    return json.loads(result["content"][0]["text"])


def confirmed(result, expected):
    return (result.get("ok") and result.get("status") == "done" and result.get("answer_id")
            and result.get("question_id") and result.get("conversation_id")
            and expected in (result.get("answer") or ""))


def main():
    if os.getenv("DOUBAO_E2E") != "1":
        print("已跳过真机测试。DOUBAO_E2E=1 会在豆包创建两段测试会话并可能消耗额度。")
        return 0
    status = call_tool("doubao_status", {}, timeout=40)
    background = os.getenv("DOUBAO_DESKTOP", "").strip().lower() == "background"
    if not status.get("usable") or (background and not status.get("desktop_verified")):
        print("客户端未就绪，先检查 doubao_status。尚未发送测试消息。")
        return 1
    expected = "山青水明"
    text = call_tool("doubao_ask", dict(question=f"请仅回复四个字「{expected}」。", mode="chat", timeout=95))
    if not confirmed(text, expected):
        print("未确认对话回复，状态为", text.get("status"), "。请先检查原对话，勿重复发送。")
        return 1
    print("PASS 对话文本和消息标识")
    with tempfile.TemporaryDirectory(dir=os.getenv("DOUBAO_TEST_DIR") or None) as folder:
        marker = "DEMO-" + secrets.token_hex(4)
        sample = Path(folder) / "中文样例.txt"
        sample.write_text("本次测试标记是 " + marker, encoding="utf-8")
        if background:
            result = call_tool("doubao_ask", dict(
                question="仅读取这个附件，原样回复其中的测试标记，不要解释。",
                mode="chat", files=[str(sample.resolve())], timeout=140), timeout=210)
        else:
            result = call_tool("doubao_ask_file", dict(
                question="仅读取这个指定的文本文件，原样回复其中的测试标记。不要读取其他文件，不做任何写入。",
                path=str(sample.resolve()), timeout=140), timeout=210)
        if not confirmed(result, marker) or result["conversation_id"] == text["conversation_id"]:
            print("未确认第二段会话中的标记，状态为", result.get("status"), "。请先检查原对话。")
            return 1
    print("PASS 独立会话和中文路径，临时样例已清理")
    return 0


if __name__ == "__main__":
    sys.exit(main())
