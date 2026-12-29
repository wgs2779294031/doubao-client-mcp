# -*- coding: utf-8 -*-
"""容错能力测试（不需要豆包客户端）。

钉住 v1.14.0 加的四件事：
  1) 连接掉了自动重连再试一次（只限只读方法，Input.* 不重放）；
  2) 等太久（socket 超时）不算掉线，不乱重连；
  3) 出错截图能落盘；
  4) 界面自检 / 弹窗探测的解析逻辑。
"""
import base64
import json
import os
import sys
import tempfile
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from websocket import (WebSocketConnectionClosedException,  # noqa: E402
                       WebSocketTimeoutException)
from doubao_client_mcp import cdp_client as cc  # noqa: E402

CASES = []


def case(name, got, want):
    CASES.append((name, got, want))


class FakeWS:
    """假 websocket：send 记下来，recv 按下发的 id 回一个结果。"""

    def __init__(self, send_exc=None, recv_exc=None, value=7):
        self.sent = []
        self.send_exc = send_exc
        self.recv_exc = recv_exc
        self.value = value
        self.closed = False
        self._ids = []

    def send(self, data):
        if self.send_exc:
            raise self.send_exc
        self.sent.append(data)
        self._ids.append(json.loads(data)["id"])

    def recv(self):
        if self.recv_exc:
            raise self.recv_exc
        return json.dumps({"id": self._ids.pop(0),
                           "result": {"result": {"value": self.value}}})

    def close(self):
        self.closed = True


def make_db(first_ws, connect_ws=None):
    db = cc.DoubaoCDP()
    db.ws = first_ws
    state = {"connects": 0}

    def fake_connect():
        state["connects"] += 1
        db.ws = connect_ws
        return db

    db.connect = fake_connect
    return db, state


class TimedWS(FakeWS):
    """Use a synthetic clock so a stalled receive never sleeps in the test."""
    def __init__(self, clock, events, previous=60):
        super().__init__()
        self.clock = clock
        self.events = iter(events)
        self.timeout = previous
        self.timeouts = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value
        self.timeouts.append(value)

    def send(self, data):
        self.clock[0] += 0.25
        super().send(data)

    def recv(self):
        delay, event = next(self.events)
        if delay > self.timeout:
            self.clock[0] += self.timeout
            raise WebSocketTimeoutException("time budget exhausted")
        self.clock[0] += delay
        if isinstance(event, Exception):
            raise event
        return super().recv() if event is None else json.dumps(event)


def timed_checks():
    clock = [0]
    with patch.object(cc.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(cc.time, "time", side_effect=AssertionError("wall clock")):
        ws = TimedWS(clock, [(1, {"method": "Page.event"}), (60, None)])
        db, state = make_db(ws)
        try:
            db.ev("1", timeout=2000, read_only=True)
            error = False
        except cc.CDPError:
            error = True
        case("JS 毫秒与传输层秒分开", json.loads(ws.sent[0])["params"]["timeout"], 2000)
        case("无关事件不延长截止时间", (error, clock[0], ws.timeouts, state["connects"]),
             (True, 3, [3, 2.75, 1.75, 60], 0))

        old = TimedWS(clock, [(1, ConnectionResetError("closed"))], previous=None)
        new = TimedWS(clock, [(0.25, None)], previous=12)
        db, state = make_db(old, new)
        case("只读重试返回", db.ev("1", timeout=3000, read_only=True), 7)
        case("重试共用剩余秒数，分别恢复两个连接", (old.timeouts, new.timeouts, state["connects"]),
             ([4, 3.75, None], [2.75, 2.5, 12], 1))

        ws = TimedWS(clock, [(1, ConnectionResetError("closed"))])
        db, state = make_db(ws, FakeWS())
        connect = db.connect
        def slow_connect():
            clock[0] += 3
            return connect()
        db.connect = slow_connect
        try:
            db.ev("1", timeout=2000, read_only=True)
        except cc.CDPError:
            pass
        case("重连耗尽预算后不再发指令", (state["connects"], db.ws.sent), (1, []))

        for method, exc in (("Input.insertText", ConnectionResetError("closed")),
                            ("Runtime.evaluate", ConnectionResetError("closed")),
                            ("DOM.getDocument", TimeoutError("timed out"))):
            ws = TimedWS(clock, [(0.25, exc)])
            db, state = make_db(ws, FakeWS())
            try:
                db._call(method, timeout=6)
                error = False
            except cc.CDPError:
                error = True
            case(method + " 失败恢复超时且不重试",
                 (error, len(ws.sent), ws.timeouts, state["connects"]), (True, 1, [6, 5.75, 60], 0))

    db, _ = make_db(FakeWS())
    db.ev = Mock(return_value='{"x":1,"y":2}')
    db._call = Mock()
    with patch.object(cc.time, "sleep"):
        db._click_rect("point", timeout=2500)
    case("点击坐标读取为毫秒，鼠标事件为秒",
         (db.ev.call_args.kwargs["timeout"], [c.kwargs["timeout"] for c in db._call.call_args_list]),
         (2500, [2.5, 2.5, 2.5]))


def main():
    timed_checks()
    # 1) Runtime.evaluate 遇到连接已关 → 重连后重试一次，拿到结果
    good = FakeWS(value=7)
    db, st = make_db(FakeWS(send_exc=WebSocketConnectionClosedException(
        "socket is already closed")), connect_ws=good)
    case("掉线自动重连并重试", (db.ev("1+1", read_only=True), st["connects"], len(good.sent)),
         (7, 1, 1))
    case("重连前旧连接被关掉", db.ws is good, True)

    # 2) 重连后还断 → 不再无限重试
    db2, st2 = make_db(FakeWS(send_exc=ConnectionResetError("reset")),
                       connect_ws=FakeWS(send_exc=ConnectionResetError("reset")))
    try:
        db2.ev("1+1", read_only=True)
        err = ""
    except cc.CDPError as e:
        err = str(e)
    case("重连后仍失败就报错不循环", (bool(err), st2["connects"]), (True, 1))

    # 3) Input.* 掉线不重放（可能把字打两遍），直接报错
    db3, st3 = make_db(FakeWS(send_exc=WebSocketConnectionClosedException(
        "socket is already closed")), connect_ws=FakeWS())
    try:
        db3._call("Input.insertText", {"text": "x"})
        err3 = ""
    except cc.CDPError as e:
        err3 = str(e)
    case("Input 方法不重试", (bool(err3), st3["connects"]), (True, 0))

    # 4) socket 等太久（超时）不算掉线，不触发重连
    db4, st4 = make_db(FakeWS(recv_exc=WebSocketTimeoutException(
        "Connection timed out")))
    try:
        db4.ev("1+1", read_only=True)
        err4 = ""
    except cc.CDPError as e:
        err4 = str(e)
    case("超时不重连", (bool(err4), st4["connects"]), (True, 0))

    # 5) _looks_like_drop 三种输入
    case("OSError 算掉线", cc.DoubaoCDP._looks_like_drop(OSError("x")), True)
    case("超时不算掉线",
         cc.DoubaoCDP._looks_like_drop(WebSocketTimeoutException("t")), False)
    case("普通错误不算掉线",
         cc.DoubaoCDP._looks_like_drop(ValueError("v")), False)

    # 6) 截图落盘
    db5 = cc.DoubaoCDP()
    db5.ws = object()
    db5._call = lambda method, params=None, timeout=90, _retry=True: {
        "result": {"data": base64.b64encode(b"\x89PNG-FAKE").decode()}}
    tmp = tempfile.mkdtemp(prefix="doubao-test-shot-")
    p = os.path.join(tmp, "shot.png")
    got_path = db5.screenshot(path=p)
    with open(got_path, "rb") as f:
        body = f.read()
    case("截图写文件", (got_path == os.path.abspath(p), body), (True, b"\x89PNG-FAKE"))

    old_dir = os.environ.get("DOUBAO_MCP_SHOT_DIR")
    os.environ["DOUBAO_MCP_SHOT_DIR"] = tmp
    try:
        auto = db5.screenshot()
        case("截图默认目录认环境变量",
             (os.path.dirname(auto) == os.path.abspath(tmp),
              os.path.basename(auto).startswith("doubao-")
              and auto.endswith(".png")), (True, True))
    finally:
        if old_dir is None:
            os.environ.pop("DOUBAO_MCP_SHOT_DIR", None)
        else:
            os.environ["DOUBAO_MCP_SHOT_DIR"] = old_dir

    # 7) health 解析：必需项缺了要进 missing_required，可选项缺了不报
    db6 = cc.DoubaoCDP()
    db6.ws = object()
    db6.ev = lambda expr, **kw: json.dumps({
        "selectors": {"input_box": 0, "contenteditable": 2,
                      "send_button": 0, "conversation_item": 5},
        "dialog": None, "options_panel": True})
    h = db6.health()
    case("health 缺必需项", h["missing_required"], ["input_box"])
    case("health 记住可选项计数", h["selectors"].get("conversation_item"), 5)
    case("health 报告选项面板", h["options_panel"], True)

    db6.ev = lambda expr, **kw: json.dumps({
        "selectors": {"input_box": 1, "contenteditable": 1,
                      "send_button": 0},
        "dialog": {"text": "确定删除对话？"}, "options_panel": False})
    h2 = db6.health()
    case("health 正常时不报缺", h2["missing_required"], [])
    case("health 带上弹窗", (h2["dialog"] or {}).get("text"), "确定删除对话？")

    # 8) blocking_dialog 解析：有弹窗 / 没弹窗
    db7 = cc.DoubaoCDP()
    db7.ws = object()
    db7.ev = lambda expr, **kw: json.dumps(
        {"text": "确定删除对话？", "buttons": ["取消", "删除"]})
    d = db7.blocking_dialog()
    case("blocking_dialog 读到按钮", d.get("buttons"), ["取消", "删除"])
    db7.ev = lambda expr, **kw: ""
    case("没有弹窗返回空", db7.blocking_dialog(), {})

    # 9) 服务端：出错带截图；弹窗/选项面板映射成结构化状态
    from doubao_client_mcp import server as srv
    real_db, real_shot = srv.DoubaoCDP, srv._shot_note

    class FakeDB:
        def __init__(self, exc=None, status=None):
            self.exc = exc
            self._status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ask(self, *a, **k):
            raise self.exc

        def wait_for_answer(self, *a, **k):
            raise self.exc

        def current_conversation(self):
            return {"conversation_id": "123", "title": "t"}

        def open_conversation(self, cid):
            pass

        def status(self):
            return dict(self._status or {})

    try:
        srv._shot_note = lambda: {"screenshot": "/tmp/shot.png"}
        srv.DoubaoCDP = lambda *a, **k: FakeDB(exc=cc.CDPError("boom"))
        r = srv.tool_doubao_ask("hi", timeout=5)
        case("ask 出错带截图", (r.get("ok"), r.get("screenshot"), r.get("error")),
             (False, "/tmp/shot.png", "boom"))

        srv.DoubaoCDP = lambda *a, **k: FakeDB(exc=cc.BlockedDialog(
            "界面上有弹窗挡着：确定删除对话？",
            dialog={"text": "确定删除对话？", "buttons": ["取消", "删除"]},
            conversation_id="123"))
        r = srv.tool_doubao_ask("hi", timeout=5)
        case("ask 遇到弹窗返回 blocked",
             (r.get("status"), (r.get("dialog") or {}).get("text"),
              r.get("conversation_id")),
             ("blocked", "确定删除对话？", "123"))

        srv.DoubaoCDP = lambda *a, **k: FakeDB(exc=cc.NeedsChoice(
            "反问", question="选哪个？", choices=[{"index": 1, "title": "A"}],
            conversation_id="123", multi=False))
        r = srv.tool_doubao_wait("123", timeout=5)
        case("wait 遇到选项面板返回 awaiting_choice",
             (r.get("status"), (r.get("choices") or [{}])[0].get("title"),
              r.get("conversation_id")),
             ("awaiting_choice", "A", "123"))

        srv.DoubaoCDP = lambda *a, **k: FakeDB(exc=cc.BlockedDialog(
            "弹窗", dialog={"text": "请重新登录"}, conversation_id="123"))
        r = srv.tool_doubao_wait("123", timeout=5)
        case("wait 遇到弹窗返回 blocked", r.get("status"), "blocked")

        srv.DoubaoCDP = lambda *a, **k: FakeDB(status={
            "cdp_alive": True, "has_input": True, "logged_in": True,
            "health": {"selectors": {"input_box": 0},
                       "missing_required": ["input_box"],
                       "dialog": None, "options_panel": False}})
        st = srv.tool_doubao_status()
        case("status 缺节点时不可用",
             (st.get("usable"), st.get("selectors_ok"),
              bool(st.get("warnings"))), (False, False, True))

        srv.DoubaoCDP = lambda *a, **k: FakeDB(status={
            "cdp_alive": True, "has_input": True, "logged_in": True,
            "health": {"selectors": {"input_box": 1, "contenteditable": 1},
                       "missing_required": [],
                       "dialog": {"text": "登录已过期"},
                       "options_panel": False}})
        st = srv.tool_doubao_status()
        case("status 弹窗警告",
             (st.get("usable"), any("弹窗" in w for w in st.get("warnings") or [])),
             (False, True))
    finally:
        srv.DoubaoCDP = real_db
        srv._shot_note = real_shot

    failed = 0
    for name, got, want in CASES:
        if got == want:
            print("PASS", name)
        else:
            print("FAIL", name, "\n  got ", repr(got), "\n  want", repr(want))
            failed += 1
    print("\n%d/%d 条通过" % (len(CASES) - failed, len(CASES)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
