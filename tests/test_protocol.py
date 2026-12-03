# -*- coding: utf-8 -*-
"""
协议层回归测试（不需要豆包客户端）

钉住三件事：
  1) 握手版本协商：客户端报一个我们不认识的版本时，回自己的最高版本，而不是原样抄回去；
  2) 长任务不再堵住协议层：一个慢工具还在跑的时候，tools/list 能立刻回；
  3) 取消生效：收到 notifications/cancelled 后，慢工具抛 CancelledError，
     服务端回 JSON-RPC -32800，而不是等它自然跑完。

做法：在进程内起一个 serve()，用管道喂请求，把慢工具换成一个可控的假工具。
失败返回 1。
"""
import io
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from doubao_client_mcp import server as srv
from doubao_client_mcp.cdp_client import CancelledError


class Capture(io.TextIOBase):
    """收集 stdout 的写入，按行取出"""

    def __init__(self):
        self.buf = []
        self.lock = threading.Lock()

    def write(self, s):
        with self.lock:
            self.buf.append(s)
        return len(s)

    def flush(self):
        pass

    def lines(self):
        with self.lock:
            return "".join(self.buf).splitlines()


def latest(cap, mid, timeout=5.0):
    """等某条响应出现，返回解析后的 dict；超时返回 None"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in cap.lines():
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == mid:
                return msg
        time.sleep(0.05)
    return None


def req(mid, method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": mid, "method": method,
                       "params": params or {}}, ensure_ascii=False) + "\n"


def slow_tool(_args, cancel=None):
    """假的长任务：最多跑 6 秒，中途检查取消"""
    for _ in range(120):
        time.sleep(0.05)
        if cancel and cancel():
            raise CancelledError("请求被调用方取消")
    return {"ok": True, "answer": "跑完了"}


def progress_tool(_args, cancel=None):
    """假的长任务：跑的过程中按进度上报器发 notification"""
    rep = srv._current_progress()
    for i in range(4):
        if rep:
            rep.update(seconds=i, message=f"第 {i} 步")
        time.sleep(0.25)
    return {"ok": True, "answer": "进度发完了"}


def progress_notifs(cap, token=None):
    """取出 notifications/progress，可按 progressToken 过滤"""
    out = []
    for line in cap.lines():
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("method") != "notifications/progress":
            continue
        p = msg.get("params") or {}
        if token is None or p.get("progressToken") == token:
            out.append(p)
    return out


def main() -> int:
    failures = []

    # 注入假工具，并让它走和真工具一样的串行路径
    srv.DISPATCH["fake_slow"] = slow_tool
    srv.CDP_TOOLS.add("fake_slow")
    srv.DISPATCH["fake_progress"] = progress_tool
    srv.CDP_TOOLS.add("fake_progress")
    # 测试里把节流压短，不然 1 秒的假任务一条进度都发不出来
    srv.PROGRESS_MIN_INTERVAL = 0.2

    cap = Capture()
    real_in, real_out, real_err = sys.stdin, sys.stdout, sys.stderr
    r_fd, w_fd = os.pipe()
    sys.stdin = os.fdopen(r_fd, "r", encoding="utf-8")
    sys.stdout = cap
    sys.stderr = io.StringIO()

    t = threading.Thread(target=srv.serve, daemon=True)
    t.start()

    def send(text):
        os.write(w_fd, text.encode("utf-8"))

    def close():
        try:
            os.close(w_fd)
        except OSError:
            pass
        t.join(timeout=8)

    try:
        # 1) 未知识别版本 → 回最高版本
        send(req(1, "initialize", {"protocolVersion": "1999-01-01"}))
        m = latest(cap, 1)
        if not m:
            failures.append("initialize 没有响应")
        else:
            got = m["result"]["protocolVersion"]
            if got != srv.LATEST_PROTOCOL:
                failures.append(f"版本协商错误：想要最高的 {srv.LATEST_PROTOCOL}，得到 {got}")
            if m["result"]["serverInfo"]["version"] != srv.SERVER_VERSION:
                failures.append("serverInfo.version 不对")

        # 2) 已知版本 → 原样回（这是唯一该回客户端版本的情况）
        send(req(2, "initialize", {"protocolVersion": "2024-11-05"}))
        m = latest(cap, 2)
        if not m or m["result"]["protocolVersion"] != "2024-11-05":
            failures.append("已知版本没有回同一版本")

        # 3) 慢工具跑着的时候，tools/list 必须立刻回
        send(req(3, "tools/call", {"name": "fake_slow", "arguments": {}}))
        time.sleep(0.3)
        t0 = time.time()
        send(req(4, "tools/list", {}))
        m = latest(cap, 4, timeout=2.0)
        if not m:
            failures.append("慢工具运行期间 tools/list 被堵住了")
        elif time.time() - t0 > 1.5:
            failures.append(f"tools/list 响应太慢：{time.time() - t0:.1f}s")

        # 4) 取消：立刻回 -32800，而不是等慢工具跑完（6 秒）
        t1 = time.time()
        send(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                         "params": {"requestId": 3}}, ensure_ascii=False) + "\n")
        m = latest(cap, 3, timeout=3.0)
        elapsed = time.time() - t1
        if not m:
            failures.append("取消后没有收到响应")
        elif "error" not in m:
            failures.append("取消没有返回错误")
        elif m["error"].get("code") != -32800:
            failures.append(f"取消错误码不对：{m['error']}")
        elif elapsed > 2.5:
            failures.append(f"取消失效，等了 {elapsed:.1f}s（慢工具本身 6s）")

        # 5) ping 仍按旧客户端兼容处理
        send(req(5, "ping", {}))
        m = latest(cap, 5, timeout=2.0)
        if not m or m.get("result") != {}:
            failures.append("ping 兼容分支失效")

        # 6) 带 progressToken 的长任务要边跑边推进度
        send(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                         "params": {"name": "fake_progress", "arguments": {},
                                    "_meta": {"progressToken": "tk-1"}}},
                        ensure_ascii=False) + "\n")
        m = latest(cap, 6, timeout=6)
        if not m or "result" not in m:
            failures.append("带 progressToken 的调用没有正常返回")
        notes = progress_notifs(cap, "tk-1")
        if len(notes) < 2:
            failures.append(f"进度通知太少：{len(notes)} 条（至少 2 条）")
        else:
            if not all("progress" in n for n in notes):
                failures.append("进度通知缺少 progress 字段")
            if not any("第" in (n.get("message") or "") for n in notes):
                failures.append("进度通知没有带上 message")

        # 7) 没给 token 就不要发进度（别往 stdio 里灌无主通知）
        before = len(progress_notifs(cap))
        send(req(7, "tools/call", {"name": "fake_progress", "arguments": {}}))
        m = latest(cap, 7, timeout=6)
        if not m or "result" not in m:
            failures.append("不带 progressToken 的调用没有正常返回")
        if len(progress_notifs(cap)) != before:
            failures.append("没给 progressToken 却发了进度通知")
    finally:
        close()
        sys.stdin, sys.stdout, sys.stderr = real_in, real_out, real_err

    for f in failures:
        print(f"FAIL {f}")
    print(f"\n{'全部通过' if not failures else f'{len(failures)} 项失败'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
