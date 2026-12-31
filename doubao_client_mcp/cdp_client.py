# -*- coding: utf-8 -*-
"""
豆包客户端 CDP 客户端

原理：
  豆包桌面客户端本质是 Chromium 应用（Chrome/147），
  用 --remote-debugging-port=9222 启动后可通过 CDP 控制。

  发消息流程：
    1. 找到 doubao-chat 页面
    2. 定位 [contenteditable=true] 输入框
    3. Input.insertText 塞入文本
    4. 手动派发 InputEvent（关键！否则 React 状态不更新，回车无效）
    5. Input.dispatchKeyEvent 回车
    6. 轮询 [data-testid*=message] 节点读回复

  为什么必须这样：
    请求必须由客户端自己发出。网页接口会被平台风控拒绝（错误码 710022004），
    本项目不构造 HTTP 请求，只在真实客户端里完成输入和发送。
"""
import base64
from collections import Counter
import json
import os
import re
import tempfile
import time
import socket
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit
from websocket import create_connection
from websocket import (WebSocketConnectionClosedException,
                       WebSocketTimeoutException)

from . import turn
from .artifacts import MEDIA_EXT, collect_local


DEFAULT_CDP_PORT = 9222

# 豆包客户端常见安装位置，按顺序探测
_CANDIDATES = [
    os.path.expandvars(r"%LOCALAPPDATA%\Doubao\Application\app\Doubao.exe"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Doubao\Doubao.exe"),
    os.path.expandvars(r"%PROGRAMFILES%\Doubao\Doubao.exe"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Doubao\Doubao.exe"),
]


def _find_client() -> str:
    """找到豆包客户端可执行文件"""
    for p in _CANDIDATES:
        if p and os.path.exists(p):
            return p
    # 找不到就返回第一个作为提示
    return _CANDIDATES[0]


CLIENT_EXE = _find_client()

# 会话路径形如 doubao://doubao-chat/chat/384xxxxxxxxxxxxxx
_CONV_PATH_RE = re.compile(r"/chat/([0-9A-Za-z_-]{4,})")

# 这些是功能页，不是会话，别当成 conversation_id
_NON_CONV_SLUGS = {
    "workbench", "skills", "cron-jobs", "drive", "plugin",
    "setting", "settings", "discover", "explore",
}


def conv_id_from_url(url: str):
    """从 URL 里取会话 ID，取不到或不是会话页就返回 None"""
    if not url:
        return None
    m = _CONV_PATH_RE.search(url)
    if not m:
        return None
    cid = m.group(1)
    return None if cid in _NON_CONV_SLUGS else cid


def cloud_workdir(conversation_id: str) -> str:
    """云电脑里这个会话的工作目录（实测 pwd 就是这个规律）。

    本地是 C:\\Users\\<用户>\\Doubao\\chats\\<日期>\\new-chat[-N]，
    云端是 /home/user/Doubao/chats/<会话ID>，没有日期层。
    """
    cid = (conversation_id or "").strip()
    return f"/home/user/Doubao/chats/{cid}" if cid else ""


def pick_library_items(items, keyword: str = "", limit: int = 30) -> dict:
    """把卡片原始数据整理成对外输出：按分类+名字排序、关键词过滤、截断。

    抽成纯函数是为了能脱开客户端单测。
    """
    rows = sorted(items, key=lambda x: (x.get("cat") or "", x.get("name") or ""))
    if keyword:
        kw = keyword.lower()
        rows = [x for x in rows
                if kw in ((x.get("name") or "")
                          + " " + " ".join(x.get("lines") or [])
                          + " " + (x.get("cat") or "")).lower()]
    total = len(rows)
    if limit and limit > 0:
        rows = rows[:limit]
    out = [{"name": x.get("name", ""), "category": x.get("cat", ""),
            "desc": ((x.get("lines") or [""])[0] if x.get("lines") else ""),
            "extra": (x.get("lines") or [])[1:]} for x in rows]
    return {"total": total, "items": out}


def shape_history(msgs: list, limit: int = 30, max_chars: int = 4000) -> dict:
    """把扫描到的原始消息整理成对外输出。

    规则：
      - 按滚动坐标（top）排时间顺序；
      - 保留已渲染的纯媒体消息 ID，跳过无法确认内容的空占位块；
      - limit>0 只留最近这么多条，0 表示全量；
      - 单条超过 max_chars 截断并标记，max_chars=0 不截断。
    抽成纯函数是为了能脱开客户端单测。
    """
    ordered = sorted(msgs, key=lambda m: m.get("top", 0))
    present = [m for m in ordered if (m.get("text") or "").strip()
               or (m.get("id") and m.get("kind") in ("image", "video"))]
    with_text = sum(bool((m.get("text") or "").strip()) for m in present)
    picked = present[-limit:] if limit and limit > 0 else present
    out = []
    clipped = 0
    for m in picked:
        text = (m.get("text") or "").strip("\r\n")
        if max_chars and len(text) > max_chars:
            text = text[:max_chars] + "…（已截断）"
            clipped += 1
        out.append({"role": m.get("role", "assistant"), "text": text,
                    "message_id": m.get("id", ""),
                    "kind": m.get("kind", "text"),
                    "from": m.get("from", "dom")})
    return {"scanned": len(ordered), "with_text": with_text, "media_only": len(present) - with_text,
            "clipped": clipped, "messages": out}


class CDPError(RuntimeError):
    pass


class SendUnknown(CDPError):
    """A send was attempted but the client has not confirmed this turn."""

    def __init__(self, message: str, conversation_id: str = ""):
        super().__init__(message)
        self.conversation_id = conversation_id or ""


class CancelledError(CDPError):
    """调用方主动取消（MCP 的 notifications/cancelled）。

    单独一个类型，方便服务端把它映射成 JSON-RPC 的 -32800，
    而不是当成普通的“调用失败”。
    """


class NeedsChoice(CDPError):
    """澄清/选项面板弹出来了，等用户选一个才继续。

    客户端会渲染一个 radio 卡片列表（fieldset.interaction-options），
    点一下选项就直接发出去，没有「确定」按钮。把选项原样交出去，
    让调用方决定选哪个，别在这儿替它猜。
    """

    def __init__(self, message: str, question: str = "", choices: list = None,
                 conversation_id: str = "", multi: bool = False, step: str = ""):
        super().__init__(message)
        self.question = question or ""
        self.choices = choices or []
        self.conversation_id = conversation_id or ""
        self.multi = multi
        self.step = step or ""


class StillRunning(CDPError):
    """等到超时，但任务还在跑（工作模式常见）。

    带上进度、已落盘的产物和会话 ID，服务端把这几个字段原样返回，
    调用方可以拿 conversation_id 再接 doubao_wait 等它跑完，
    而不是像普通错误那样两眼一抹黑。
    """

    def __init__(self, message: str, progress: dict = None,
                 artifacts: list = None, conversation_id: str = "",
                 answer: str = ""):
        super().__init__(message)
        self.progress = progress or {}
        self.artifacts = artifacts or []
        self.conversation_id = conversation_id or ""
        self.answer = answer or ""


class BlockedDialog(CDPError):
    """界面上弹了模态对话框（确认框、提示框），不处理就没法继续。

    跟 NeedsChoice 的区别：选项面板是任务自己在问问题（能用 doubao_choose 答），
    对话框是客户端/系统的确认（登录失效、确认删除、权限提示），
    得先去客户端窗口把它处理掉。
    """

    def __init__(self, message: str, dialog: dict = None,
                 conversation_id: str = ""):
        super().__init__(message)
        self.dialog = dialog or {}
        self.conversation_id = conversation_id or ""


# 界面关键节点自检清单：(名字, 选择器, 是不是必须有)
# 豆包客户端一改版，先看这张表哪项变成 0 就知道哪儿坏了。
SELECTOR_CHECKS = [
    ("input_box", '[data-testid="chat_input_input"]', True),
    ("contenteditable", '[contenteditable="true"]', True),
    ("send_button", '[data-testid="chat_input_send_button"]', False),
    ("mode_chip", '[data-testid="chat_input_action_mode"]', False),
    ("model_chip", '[data-testid="chat_input_action_model"]', False),
    ("conversation_item", '[data-testid="conversation-list-v2-item"]', False),
    ("message_text", '[data-testid="message_text_content"]', False),
]

# _call 里允许「掉线重连后再试一次」的方法。只读类才重放：
# Input.* 如果一半断了，重放可能把字打两遍，宁可报错。
_RECONNECT_SAFE = ("Page.captureScreenshot", "DOM.getDocument")


class DoubaoCDP:
    """连接豆包客户端"""

    def __init__(self, port: int = None, timeout: int = 60):
        from .runtime import background_desktop, port_number, requires_verification
        self.port = port_number(port)
        self._instance_mode = (requires_verification(), background_desktop())
        self._target_id = None
        self._owner_identity = None
        self.timeout = timeout
        self.ws = None
        self._mid = 0
        self._retry_deadline = None
        self._page_url = None
        # 最近一次 ask 的副产物，给上层拼返回值用
        self.last_artifacts = []
        self.last_attachments = None
        self.last_stop = None
        # Standalone callers retain the original behaviour. MCP cancellation only detaches.
        self.stop_on_cancel = True
        self.last_env = None
        self.last_permission = None
        self.last_project = None
        self.last_capabilities = {}
        self.last_model = None
        self._art_baseline = {}
        self.turn_context = {}
        self.on_turn_update = None
        self._sending_to = None
        self._send_cancel = None
        self._enter_attempted = False

    # ---------- 连接管理 ----------

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _verify_owner(self):
        from . import instances, runtime
        mode = (instances.requires_verification(), runtime.background_desktop())
        if mode != self._instance_mode:
            raise CDPError("实例模式已变化，拒绝重连")
        if not mode[0]:
            return
        if self.port == DEFAULT_CDP_PORT or self.port != runtime.port_number():
            raise CDPError("独立实例必须使用配置的非主端口")
        identity = instances.verified_identity(self.port)
        if self._owner_identity not in (None, identity):
            raise CDPError("调试端口所属进程已变化，拒绝继续")
        self._owner_identity = identity

    def _connect_timeout(self, limit):
        if self._retry_deadline is None:
            return limit
        left = self._retry_deadline - time.monotonic()
        if left <= 0:
            raise CDPError("CDP 重连已超时")
        return min(limit, left) if limit is not None else left

    def _local_json(self, path, timeout):
        # A direct HTTPConnection never uses proxy environment variables or follows redirects.
        self._verify_owner()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=self._connect_timeout(timeout))
        try:
            conn.request("GET", path)
            reply = conn.getresponse()
            try:
                if reply.status != 200:
                    raise CDPError("本机调试接口未正常响应")
                return json.loads(reply.read())
            finally:
                reply.close()
        except (OSError, HTTPException, ValueError) as exc:
            raise CDPError(f"调试端口 {self.port} 未就绪，未切换到其他实例") from exc
        finally:
            conn.close()

    def is_alive(self) -> bool:
        """CDP 端口是否可用"""
        try:
            data = self._local_json("/json/version", 3)
            self._verify_owner()
            return isinstance(data, dict) and bool(re.fullmatch(
                rf"ws://127\.0\.0\.1:{self.port}/devtools/browser/[A-Za-z0-9_-]+",
                data.get("webSocketDebuggerUrl", "")))
        except (CDPError, TypeError):
            return False

    def _find_chat_target(self):
        """Only a unique Doubao chat page, or the previously bound target, is eligible."""
        tabs = self._local_json("/json", 8)
        if not isinstance(tabs, list):
            raise CDPError("调试页面列表无效")
        candidates = []
        for t in tabs:
            if not isinstance(t, dict) or t.get("type") != "page":
                continue
            if self._target_id is not None and t.get("id") != self._target_id:
                continue
            raw = t.get("url")
            if not isinstance(raw, str) or not raw.startswith("doubao://doubao-chat/"):
                continue
            url = urlsplit(raw)
            if url.path == "/chat" or url.path.startswith("/chat/"):
                candidates.append(t)
        if len(candidates) != 1:
            raise CDPError("无法唯一确定原豆包聊天页面，请检查客户端窗口")
        target = candidates[0]
        tid = target.get("id")
        if (not isinstance(tid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", tid)
                or target.get("webSocketDebuggerUrl") != f"ws://127.0.0.1:{self.port}/devtools/page/{tid}"):
            raise CDPError("调试地址与指定端口或页面 ID 不符，未连接")
        return target

    def connect(self):
        if self.ws is not None:
            self.close()
        target = self._find_chat_target()
        self._verify_owner()
        # Supply a pre-connected loopback socket: older websocket-client releases
        # ignore http_no_proxy when no explicit HTTP proxy is configured.
        peer = ("127.0.0.1", self.port)
        raw = socket.create_connection(peer, timeout=self._connect_timeout(self.timeout))
        try:
            handshake_timeout = self._connect_timeout(self.timeout)
            if self._retry_deadline is not None:
                # Pre-connected sockets keep the TCP timeout during the handshake.
                raw.settimeout(handshake_timeout)
            ws = create_connection(target["webSocketDebuggerUrl"], socket=raw,
                                   timeout=handshake_timeout, suppress_origin=True, redirect_limit=0)
            if ws.getstatus() != 101 or ws.sock is not raw or raw.getpeername() != peer:
                raise CDPError("调试握手或目标地址不符，未连接")
            self._verify_owner()
            if self._retry_deadline is not None:
                ws.settimeout(self.timeout)
        except BaseException:
            raw.close()
            raise
        self.ws = ws
        self._page_url = target["url"]
        self._target_id = target["id"]
        return self

    @staticmethod
    def _shutdown(ws):
        # websocket-client may set connected=False on a close frame while
        # retaining the socket. Its graceful close() then returns immediately.
        try:
            ws.shutdown()
        except Exception:
            pass

    def close(self):
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
            finally:
                self._shutdown(ws)

    def __enter__(self):
        return self.connect()

    def __exit__(self, *a):
        self.close()

    # ---------- CDP 基础调用 ----------

    def _call(self, method: str, params: dict = None, timeout: float = 90,
              _retry: bool = True, _read_only: bool = False) -> dict:
        """One monotonic budget in seconds for sending, receiving and any safe retry."""
        safe = method in _RECONNECT_SAFE or (method == "Runtime.evaluate" and _read_only)
        deadline = time.monotonic() + timeout

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise CDPError(f"CDP 无响应（{method}，等待 {timeout:g}s）")
            return left

        while True:
            ws = self.ws
            if not ws:
                raise CDPError("未连接，先调用 connect()")
            if self._instance_mode[1] and not safe:
                # Never send input if the private desktop has become active.
                self._verify_owner()
            self._mid += 1
            mid = self._mid
            payload = json.dumps({"id": mid, "method": method, "params": params or {}})
            setter = getattr(ws, "settimeout", None)
            getter = getattr(ws, "gettimeout", None)
            previous = getter() if callable(getter) else self.timeout
            phase = "发送"
            try:
                left = remaining()
                if callable(setter):
                    setter(left)
                ws.send(payload)
                phase = "读取"
                while True:
                    # CDP events unrelated to this request must not reset its deadline.
                    left = remaining()
                    if callable(setter):
                        setter(left)
                    frame = ws.recv()
                    if frame in ("", b""):
                        raise WebSocketConnectionClosedException("CDP peer closed")
                    msg = json.loads(frame)
                    remaining()
                    if msg.get("id") != mid:
                        continue
                    if "error" in msg:
                        raise CDPError(f"CDP 返回错误（{method}）: {msg['error']}")
                    return msg
            except CDPError:
                raise
            except Exception as exc:
                dropped = self._looks_like_drop(exc)
                if dropped or isinstance(exc, (WebSocketTimeoutException, TimeoutError, socket.timeout)):
                    self._shutdown(ws)
                if not (safe and _retry and dropped):
                    raise CDPError(f"CDP {phase}失败（{method}）: {type(exc).__name__}: {exc}") from exc
            finally:
                # Always restore the same socket, never a replacement created on retry.
                if callable(setter):
                    try:
                        setter(previous)
                    except OSError:
                        # A closed descriptor cannot be reused with the wrong timeout.
                        pass
            _retry = False
            remaining()
            self._retry_deadline = deadline
            try:
                self._reconnect()
            except CDPError:
                raise
            except Exception as exc:
                raise CDPError(f"CDP 重连失败（{method}）: {type(exc).__name__}") from exc
            finally:
                self._retry_deadline = None
            remaining()

    @staticmethod
    def _looks_like_drop(e: Exception) -> bool:
        """这个异常是不是「连接没了」，而不是「等太久」或普通错误。"""
        if isinstance(e, (WebSocketTimeoutException, socket.timeout, TimeoutError)):
            return False
        if isinstance(e, (WebSocketConnectionClosedException, ConnectionError,
                          BrokenPipeError, OSError)):
            return True
        # websocket-client 老版本没有专门的类，靠文案兜底
        s = str(e).lower()
        return any(k in s for k in ("already closed", "connection closed",
                                    "broken pipe", "connection reset"))

    def _reconnect(self) -> None:
        """重连必须仍是原进程和原页面，不切换到其他聊天窗口。"""
        try:
            self.close()
        except Exception:
            pass
        self.connect()

    def ev(self, expr: str, await_p: bool = False, timeout: int = 60000,
           read_only: bool = False):
        """JS 超时保持毫秒，传输层另留一秒接收回执。仅只读脚本可重试。"""
        r = self._call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_p,
            "timeout": timeout,
        }, timeout=timeout / 1000 + 1, _read_only=read_only)
        res = r.get("result") or {}
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            raise CDPError(f"JS 异常: {exc.get('text')} {exc.get('exception', {}).get('description', '')}")
        return (res.get("result") or {}).get("value")

    def screenshot(self, path: str = None) -> str:
        """抓一张当前窗口的截图，存到本地，返回绝对路径。

        默认存到系统临时目录的 doubao-mcp-shots/ 下；
        想放别处就设环境变量 DOUBAO_MCP_SHOT_DIR，或者直接传 path。
        """
        if not self.ws:
            self.connect()
        r = self._call("Page.captureScreenshot", {"format": "png"}, timeout=15)
        data = (r.get("result") or {}).get("data") or ""
        if not data:
            raise CDPError("截图失败：CDP 返回空数据")
        if not path:
            folder = (os.environ.get("DOUBAO_MCP_SHOT_DIR")
                      or os.path.join(tempfile.gettempdir(), "doubao-mcp-shots"))
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder,
                                "doubao-%s.png" % time.strftime("%Y%m%d-%H%M%S"))
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        return os.path.abspath(path)

    def blocking_dialog(self) -> dict:
        """当前有没有挡路的模态弹窗（确认框、提示框）。

        有就返回 {"text": 弹窗文案前 200 字, "buttons": [按钮文字]}；没有返回 {}。
        只认可见的 role=alertdialog / role=dialog。
        """
        if not self.ws:
            self.connect()
        raw = self.ev("""(() => {
          // 不能只看 offsetParent：position:fixed 的弹窗 offsetParent 恒为 null
          const vis = e => {
            if (!e) return false;
            const r = e.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            const s = getComputedStyle(e);
            return s.display !== 'none' && s.visibility !== 'hidden'
                   && s.opacity !== '0';
          };
          const dlg = [...document.querySelectorAll(
              '[role="alertdialog"], [role="dialog"]')].find(vis);
          if (!dlg) return '';
          const text = (dlg.innerText || '').trim().slice(0, 200);
          const buttons = [...dlg.querySelectorAll('button')].filter(vis)
            .map(b => (b.innerText || b.getAttribute('aria-label') || '').trim())
            .filter(Boolean).slice(0, 6);
          return JSON.stringify({text: text, buttons: buttons});
        })()""", timeout=8000)
        if not raw:
            return {}
        try:
            d = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return {}
        return d if d and (d.get("text") or d.get("buttons")) else {}

    def health(self) -> dict:
        """界面自检：关键选择器还在不在、现在有没有弹窗/选项面板挡着。

        返回 {"selectors": {名字: 命中数}, "missing_required": [缺失的必需项],
              "dialog": {...} 或 null, "options_panel": bool}
        """
        if not self.ws:
            self.connect()
        spec = [[name, sel] for name, sel, _req in SELECTOR_CHECKS]
        raw = self.ev("""(() => {
          const spec = %s;
          const selectors = {};
          for (const [name, sel] of spec) {
            selectors[name] = document.querySelectorAll(sel).length;
          }
          const vis = e => {
            if (!e) return false;
            const r = e.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            const s = getComputedStyle(e);
            return s.display !== 'none' && s.visibility !== 'hidden'
                   && s.opacity !== '0';
          };
          const dlg = [...document.querySelectorAll(
              '[role="alertdialog"], [role="dialog"]')].find(vis);
          let dialog = null;
          if (dlg) dialog = {text: (dlg.innerText || '').trim().slice(0, 200)};
          const opt = document.querySelector('[class*="interaction-options"]');
          return JSON.stringify({selectors: selectors, dialog: dialog,
                                 options_panel: !!(opt && vis(opt))});
        })()""" % json.dumps(spec), timeout=10000)
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        selectors = data.get("selectors") or {}
        missing = [name for name, _sel, req in SELECTOR_CHECKS
                   if req and not selectors.get(name)]
        return {
            "selectors": selectors,
            "missing_required": missing,
            "dialog": data.get("dialog"),
            "options_panel": bool(data.get("options_panel")),
        }

    # ---------- 状态查询 ----------

    _LOGIN_JS = """[...document.querySelectorAll('button,[role=button]')].some(
      e => e.offsetWidth && /^(登录|立即登录|登录豆包|扫码登录)$/.test(e.innerText?.trim()))"""

    def status(self) -> dict:
        """检查客户端可用性"""
        info = {
            "cdp_alive": self.is_alive(),
            "port": self.port,
            "page_url": None,
            "logged_in": None,
            "has_input": None,
        }
        if not info["cdp_alive"]:
            return info
        try:
            self.connect()
            info["page_url"] = self._page_url
            info["title"] = self.ev("document.title")
            state = self.ev("""(() => {
              const input = document.querySelector('[data-testid="chat_input_input"]');
              const ready = !!(input && input.getBoundingClientRect().width &&
                               (input.isContentEditable || input.querySelector('[contenteditable="true"]')));
              const login = __LOGIN__;
              return {ready, login, loading: !document.body || document.readyState === 'loading'
                      || (!ready && !login && !document.body.innerText?.trim())};
            })()""".replace("__LOGIN__", self._LOGIN_JS), read_only=True)
            info["has_input"] = bool(state.get("ready"))
            info["loading"] = bool(state.get("loading"))
            if not info["loading"] and (state.get("ready") or state.get("login")):
                info["logged_in"] = not state.get("login")
            try:
                info["health"] = self.health()
            except Exception as e:
                info["health"] = {"error": str(e)}
        except Exception as e:
            info["error"] = str(e)
        finally:
            self.close()
        return info

    # ---------- 会话（conversation） ----------

    def current_conversation(self) -> dict:
        """当前打开的是哪个会话"""
        page = self.ev("({href: location.href, title: document.title})",
                       timeout=8000, read_only=True)
        if not isinstance(page, dict):
            raise CDPError("未能识别当前会话")
        href, title = page.get("href") or "", page.get("title") or ""
        return {
            "conversation_id": conv_id_from_url(href),
            "url": href,
            "title": title.replace(" - 豆包", "").strip(),
        }

    # 侧边栏会话列表。优先锚定 conversation-list-v2-item，
    # 拿不到时退化为全页扫 /chat/<id> 锚点。
    _CONV_LIST_JS = r"""
    (() => {
      const seen = Object.create(null);
      const out = [];
      const add = (id, title) => {
        if (!id || seen[id]) return;
        seen[id] = 1;
        out.push({
          conversation_id: id,
          title: (title || '').replace(/\s+/g, ' ').trim().slice(0, 80)
        });
      };
      document.querySelectorAll('[data-testid="conversation-list-v2-item"]').forEach(el => {
        const a = el.querySelector('a[href*="/chat/"]');
        const m = a ? (a.getAttribute('href') || '').match(/\/chat\/([0-9A-Za-z_-]+)/) : null;
        if (m) add(m[1], el.innerText);
      });
      if (!out.length) {
        document.querySelectorAll('a[href*="/chat/"]').forEach(a => {
          const m = (a.getAttribute('href') || '').match(/\/chat\/([0-9A-Za-z_-]+)/);
          if (m) add(m[1], a.innerText);
        });
      }
      return JSON.stringify(out);
    })()
    """

    def list_conversations(self, limit: int = 20, keyword: str = "") -> list:
        """列出侧边栏可见的会话（只读，不会切换界面）"""
        if not self.ws:
            self.connect()
        raw = self.ev(self._CONV_LIST_JS, timeout=12000)
        try:
            items = json.loads(raw) if raw else []
        except Exception:
            items = []
        items = [x for x in items
                 if x.get("conversation_id") not in _NON_CONV_SLUGS]
        if keyword:
            k = str(keyword).strip()
            items = [x for x in items if k in (x.get("title") or "")]
        try:
            limit = max(1, int(limit))
        except Exception:
            limit = 20
        return items[:limit]

    # 优先点侧边栏锚点：走 SPA 路由，不整页重载，最接近真人操作
    _CLICK_CONV_JS = r"""
    (() => {
      const cid = "__CID__";
      const a = document.querySelector('a[href="/chat/' + cid + '"]')
             || document.querySelector('a[href$="/chat/' + cid + '"]');
      if (a) { a.scrollIntoView({block: 'center'}); a.click(); return 'clicked'; }
      const item = [...document.querySelectorAll('[data-testid="conversation-list-v2-item"]')]
        .find(el => (el.innerText || '').indexOf(cid) >= 0);
      if (item) { item.click(); return 'clicked-item'; }
      return 'not-found';
    })()
    """

    def _wait_conv(self, cid: str, wait: int) -> bool:
        """等 URL 切到目标会话，并且输入框已就绪"""
        deadline = time.monotonic() + max(3, int(wait))
        while time.monotonic() < deadline:
            time.sleep(0.6)
            try:
                href = self.ev("location.href", timeout=5000, read_only=True) or ""
                if conv_id_from_url(href) != cid:
                    continue
                if self.ev("document.querySelectorAll('[contenteditable=\"true\"]')"
                           ".length > 0", timeout=5000):
                    return True
            except CDPError:
                # 导航过程中执行上下文会被销毁，继续等
                continue
        return False

    def open_conversation(self, conversation_id: str, wait: int = 25) -> dict:
        """切到指定会话。三级降级：点侧边栏 → 改 location → Page.navigate"""
        cid = str(conversation_id).strip()
        if not re.fullmatch(r"[0-9A-Za-z_-]{4,64}", cid):
            raise CDPError(f"非法的会话 ID: {cid!r}")
        if not self.ws:
            self.connect()

        if conv_id_from_url(self.ev("location.href", timeout=8000, read_only=True) or "") == cid:
            return self.current_conversation()

        # 1) 点侧边栏
        try:
            self.ev(self._CLICK_CONV_JS.replace("__CID__", cid), timeout=8000)
        except CDPError:
            # 回执丢失时只查证跳转结果，不再发起第二种导航。
            if self._wait_conv(cid, wait):
                return self.current_conversation()
            raise
        if self._wait_conv(cid, wait):
            return self.current_conversation()

        # 2) 会话不在侧边栏时，先试 CDP 层导航
        try:
            self._call("Page.navigate",
                       {"url": f"doubao://doubao-chat/chat/{cid}"}, timeout=15)
        except CDPError:
            if self._wait_conv(cid, wait):
                return self.current_conversation()
            raise
        if self._wait_conv(cid, wait):
            return self.current_conversation()

        # 3) 兜底：页内路由跳转
        try:
            self.ev(f"location.href = '/chat/{cid}', 'nav'", timeout=8000)
        except CDPError:
            pass
        if self._wait_conv(cid, wait):
            return self.current_conversation()

        raise CDPError(
            f"打开会话超时：{cid}。可能该会话已删除、不属于当前账号，"
            f"或客户端未登录。可用 doubao_conversations 确认可用 ID。")

    # ---------- 历史正文 ----------

    # 消息列表是虚拟列表（class 带 v_list_scroller），一屏只挂几屏 DOM，
    # 所以要滚动着扫过去才拿得全。每条消息都有稳定的 data-message-id。
    #
    # 但更狠的问题：滚远之后，助手消息的正文会被客户端卸载，DOM 里只剩几十像素的占位块，
    # 怎么滚回来都不补渲染。好在 React 的 props 里还留着完整消息对象
    # （props.children[0].props.children.props.message，message_id 能对上），
    # 里面的 tts_content 就是全文。所以：DOM 有字就用 DOM，没有或更短就用 tts_content。
    _MEDIA_KIND_JS = r"""((e) => {
      if (e.querySelector('video[src],[data-testid="message_video_content"] video')) return 'video';
      const images = e.querySelectorAll('[data-testid="message_image_content"] img');
      if ([...images].some(i => i.complete && i.naturalWidth > 0)) return 'image';
      return 'other';
    })(e)"""
    _MSG_COLLECT_JS = r"""
    (() => {
      const sc = document.querySelector('[class*="v_list_scroller"]');
      if (!sc) return '';
      const sr = sc.getBoundingClientRect();

      const fiberText = (el, mid) => {
        const key = Object.keys(el).find(x => x.startsWith('__reactFiber$'));
        if (!key) return '';
        const seen = [];
        let best = '';
        const walk = (o, d) => {
          if (!o || typeof o !== 'object' || d > 6 || seen.indexOf(o) >= 0) return;
          seen.push(o);
          if (o.message_id && String(o.message_id) === mid) {
            const t = (typeof o.tts_content === 'string' && o.tts_content)
              || (typeof o.content === 'string' ? o.content : '');
            if (t && t.length > best.length) best = t;
          }
          const keys = Object.keys(o);
          for (let i = 0; i < keys.length; i++) {
            const k = keys[i];
            if (k === 'return' || k === '_owner' || k === 'stateNode') continue;
            let v; try { v = o[k]; } catch (e) { continue; }
            if (v && typeof v === 'object') walk(v, d + 1);
          }
        };
        const f = el[key];
        try { walk(f.memoizedProps, 0); } catch (e) {}
        try { if (f.return) walk(f.return.memoizedProps, 0); } catch (e) {}
        return best;
      };

      const out = [];
      document.querySelectorAll('[data-testid="message_content"]').forEach(e => {
        const id = e.getAttribute('data-message-id') || '';
        if (!id) return;
        const dom = [...e.querySelectorAll('[data-testid="message_text_content"]')]
          .map(b => b.innerText || b.textContent || '').filter(Boolean).join('\n');
        const fib = fiberText(e, id);
        const text = fib.length > dom.length ? fib : dom;
        const r = e.getBoundingClientRect();
        out.push({
          id: id,
          role: (e.closest('.justify-end') ? 'user' : 'assistant'),
          top: Math.round(r.top - sr.top + sc.scrollTop),
          text: text,
          kind: text ? 'text' : __MEDIA_KIND__,
          from: fib.length > dom.length ? 'fiber' : 'dom'
        });
      });
      return JSON.stringify({
        sh: sc.scrollHeight, ch: sc.clientHeight,
        st: Math.round(sc.scrollTop), items: out,
        missing: document.querySelectorAll('[data-testid="message_content"]').length !== out.length
      });
    })()
    """.replace("__MEDIA_KIND__", _MEDIA_KIND_JS)

    def history(self, conversation_id: str = None, limit: int = 30,
                max_chars: int = 4000, settle: float = 0.28, checkpoint=None) -> dict:
        """导出会话历史正文：用户问了什么、助手答了什么，按时间顺序。

        工作模式的助手消息在 DOM 里可能是折叠态（opacity 0 / height 0），
        但文字还在，所以取 innerText，空了再退 textContent。
        虚拟列表只挂可视区，这里从上往下逐屏扫，按 data-message-id 去重，
        再用滚动坐标排序，扫完把滚动条放回底部，不改变你看的位置。
        """
        if not self.ws:
            self.connect()
        if conversation_id:
            self.open_conversation(conversation_id)
        conv = self._checked_conversation(conversation_id or None)
        cid = conv.get("conversation_id")

        scroller = "document.querySelector('[class*=\"v_list_scroller\"]')"
        # 只取最近 N 条时，从底部往上翻就够，别把整段历史都扫一遍
        want_all = not limit or limit <= 0
        if want_all:
            if checkpoint:
                checkpoint()
            self._checked_conversation(cid)
            self.ev(f"(() => {{ const sc = {scroller}; if (sc) sc.scrollTop = 0; return 'ok'; }})()",
                    timeout=6000)
            time.sleep(max(settle, 0.6))

        seen = {}
        reached_end = False
        incomplete = False
        started_at_top = False
        for steps in range(600):
            if checkpoint:
                checkpoint()
            self._checked_conversation(cid)
            raw = self.ev(self._MSG_COLLECT_JS, timeout=8000, read_only=True)
            if not raw:
                # 短会话没有虚拟列表，直接抓一次
                raw2 = self.ev("""(() => {
                  const out = [];
                  document.querySelectorAll('[data-testid="message_content"]').forEach(e => {
                    const id = e.getAttribute('data-message-id') || '';
                    if (!id) return;
                    const parts = [...e.querySelectorAll('[data-testid="message_text_content"]')]
                      .map(b => b.innerText || b.textContent || '').filter(Boolean);
                    out.push({id: id,
                              role: (e.closest('.justify-end') ? 'user' : 'assistant'),
                              top: out.length,
                              text: parts.join('\\n'),
                              kind: parts.length ? 'text' : __MEDIA_KIND__});
                  });
                  return JSON.stringify({sh: 0, ch: 0, st: 0, items: out,
                    missing: document.querySelectorAll('[data-testid="message_content"]').length !== out.length});
                })()""".replace("__MEDIA_KIND__", self._MEDIA_KIND_JS), timeout=8000)
                raw = raw2
                if not raw:
                    break
            try:
                d = json.loads(raw)
            except (TypeError, ValueError):
                break
            if (not isinstance(d, dict) or not isinstance(d.get("items"), list)
                    or any(not isinstance(d.get(k), (int, float)) for k in ("st", "sh", "ch"))):
                break
            if not steps:
                started_at_top = d.get("st", -1) in range(4)
            incomplete = incomplete or d.get("missing", False) or not d["items"]
            for it in d["items"]:
                if not isinstance(it, dict) or not it.get("id"):
                    incomplete = True
                    continue
                old = seen.get(it["id"])
                # 同一 id 出现多次时留文字更全的那份（流式/折叠会变）
                if (old is None or len(it.get("text") or "") > len(old.get("text") or "")
                        or (not old.get("text") and it.get("kind") in ("image", "video"))):
                    seen[it["id"]] = it
            if not d.get("sh"):
                reached_end = d.get("sh") == 0 and bool(d["items"]) and not steps
                break
            if want_all:
                done = d["st"] + d["ch"] >= d["sh"] - 3
            else:
                # 多留 3 条余量，防止边界那两条重复/被裁；
                # 只数真正有文字的，占位块不算
                with_text = sum(1 for m in seen.values() if (m.get("text") or "").strip())
                done = with_text >= limit + 3 or d["st"] <= 3
            if done:
                reached_end = True
                break
            if checkpoint:
                checkpoint()
            self._checked_conversation(cid)
            step = -0.85 if not want_all else 0.85
            self.ev(f"""(() => {{
              const sc = {scroller};
              if (sc) sc.scrollBy(0, Math.round(sc.clientHeight * {step}));
              return 'ok';
            }})()""", timeout=6000)
            time.sleep(settle)

        if checkpoint:
            checkpoint()
        self._checked_conversation(cid)
        # 滚动条放回底部，别把用户晾在中间
        self.ev(f"""(() => {{
          const sc = {scroller};
          if (sc) sc.scrollTop = sc.scrollHeight;
          return 'ok';
        }})()""", timeout=6000)

        shaped = shape_history(list(seen.values()), limit=limit, max_chars=max_chars)
        skipped = shaped["scanned"] - shaped["with_text"] - shaped["media_only"]
        return {"conversation_id": conv.get("conversation_id"),
                "title": conv.get("title"),
                "complete": bool(want_all and started_at_top and reached_end
                                 and not skipped
                                 and shaped["scanned"] and not incomplete and not shaped["clipped"]),
                "scanned": shaped["scanned"],
                "with_text": shaped["with_text"],
                "media_only": shaped["media_only"], "skipped": skipped,
                "returned": len(shaped["messages"]),
                "scroll_steps": steps + 1,
                "clipped": shaped["clipped"],
                "messages": shaped["messages"]}

    # ---------- 工作台 / 技能 / 插件 ----------

    # 这几个是客户端自己的功能页，路由固定，卡片结构也接近：
    # 工作台是 article.card-*，技能/插件是 div[class*=storeCard]。
    # 卡片 innerText 的第一行是名字，后面是简介和「已使用 X 万次」这类元信息，
    # 所属分类取最近一个 section 的第一行。
    _LIB_ROUTES = {
        "workbench": "workbench",
        "skill": "skills",
        "plugin": "skills",
        "partner": "skills",
    }
    _LIB_TABS = {"skill": "技能", "plugin": "插件", "partner": "工作伙伴"}

    _CARDS_JS = r"""
    (() => {
      const out = [];
      document.querySelectorAll('article, [class*="storeCard"], [class*="card-"]').forEach(c => {
        const r = c.getBoundingClientRect();
        if (r.width < 120 || r.height < 60) return;
        const txt = (c.innerText || '').trim();
        if (!txt) return;
        const lines = txt.split('\n').map(s => s.trim()).filter(Boolean);
        if (!lines.length) return;
        const sec = c.closest('section');
        out.push({
          name: lines[0],
          lines: lines.slice(1, 4),
          cat: sec ? ((sec.innerText || '').trim().split('\n')[0] || '') : '',
          key: txt.slice(0, 60)
        });
      });
      return JSON.stringify(out);
    })()
    """

    _SCROLL_STEP_JS = r"""
    (() => {
      const cands = [...document.querySelectorAll('*')].filter(e => {
        const s = getComputedStyle(e);
        return (s.overflowY === 'auto' || s.overflowY === 'scroll')
          && e.scrollHeight > e.clientHeight + 80
          && e.getBoundingClientRect().height > 300;
      });
      if (!cands.length) return 'none';
      const e = cands.sort((a, b) => b.scrollHeight - a.scrollHeight)[0];
      if (e.scrollTop <= 0) return 'top';
      const before = e.scrollTop;
      e.scrollBy(0, -Math.round(e.clientHeight * 0.8));
      return e.scrollTop < before ? 'moved' : 'bottom';
    })()
    """

    def _click_tab(self, label: str) -> bool:
        """点功能页顶部的标签（插件 / 技能 / 工作伙伴）"""
        pos = self.ev("""((label) => {
          const bs = [...document.querySelectorAll('button')]
            .filter(b => ((b.innerText || '').trim()) === label);
          const b = bs.sort((a, b) => a.getBoundingClientRect().x
                                    - b.getBoundingClientRect().x)[0];
          if (!b) return '';
          const r = b.getBoundingClientRect();
          return JSON.stringify({x: Math.round(r.x + r.width / 2),
                                 y: Math.round(r.y + r.height / 2)});
        })(""" + json.dumps(label, ensure_ascii=False) + ")", timeout=6000)
        if not pos:
            return False
        p = json.loads(pos)
        self._click_at(p["x"], p["y"])
        time.sleep(2.0)
        return True

    def library(self, kind: str = "workbench", limit: int = 30,
                keyword: str = "", restore: bool = True) -> dict:
        """读客户端的「工作台 / 技能 / 插件 / 工作伙伴」列表。

        这些页都是懒加载 + 滚动加载，所以先滚到底把卡片攒齐，再滚回顶部；
        restore=True 时最后切回调用前的页面（通常是你在看的会话）。
        """
        kind = (kind or "workbench").lower()
        route = self._LIB_ROUTES.get(kind)
        if not route:
            raise CDPError(f"未知类型：{kind}（可用 workbench / skill / plugin / partner）")
        if not self.ws:
            self.connect()

        before = self.ev("location.href", timeout=6000)
        try:
            self._call("Page.navigate", {
                "url": f"chrome://doubao-chat/chat/{route}"}, timeout=8)
            time.sleep(2.5)
            if kind in self._LIB_TABS:
                self._click_tab(self._LIB_TABS[kind])

            seen = {}
            steps = 0
            # 先到顶，再一屏一屏往下滚
            self.ev("""(() => {
              const cands = [...document.querySelectorAll('*')].filter(e => {
                const s = getComputedStyle(e);
                return (s.overflowY === 'auto' || s.overflowY === 'scroll')
                  && e.scrollHeight > e.clientHeight + 80
                  && e.getBoundingClientRect().height > 300;
              });
              if (cands.length) cands.sort((a, b) => b.scrollHeight - a.scrollHeight)[0].scrollTop = 0;
              return 'ok';
            })()""", timeout=6000)
            time.sleep(0.6)

            for steps in range(40):
                for it in json.loads(self.ev(self._CARDS_JS, timeout=10000)):
                    seen[it["key"]] = it
                moved = self.ev("""(() => {
                  const cands = [...document.querySelectorAll('*')].filter(e => {
                    const s = getComputedStyle(e);
                    return (s.overflowY === 'auto' || s.overflowY === 'scroll')
                      && e.scrollHeight > e.clientHeight + 80
                      && e.getBoundingClientRect().height > 300;
                  });
                  if (!cands.length) return 'none';
                  const e = cands.sort((a, b) => b.scrollHeight - a.scrollHeight)[0];
                  const before = e.scrollTop;
                  e.scrollBy(0, Math.round(e.clientHeight * 0.8));
                  return e.scrollTop > before ? 'moved' : 'bottom';
                })()""", timeout=8000)
                if moved != "moved":
                    break
                time.sleep(0.35)

            items = pick_library_items(seen.values(), keyword=keyword, limit=limit)
            return {"kind": kind, "total": items["total"],
                    "returned": len(items["items"]),
                    "scroll_steps": steps + 1,
                    "items": items["items"]}
        finally:
            if restore and before:
                try:
                    self._call("Page.navigate", {"url": before}, timeout=8)
                    time.sleep(1.5)
                except Exception:
                    pass

    # ---------- 模式（对话 / 工作） ----------

    # 模式切换是输入框上方的胶囊，滑块用 translateX 表示选中项：0=对话，一个按钮宽=工作。
    # 注意：这个胶囊只出现在「新建」页（/chat），已存在的会话页没有，会话类型是自带的。
    _MODE_JS = r"""
    (() => {
      const sw = document.querySelector('[data-testid="conversation-mode-switch"]');
      if (!sw) return JSON.stringify({mode: null});
      const ind = sw.querySelector('div[aria-hidden="true"]');
      const btn = sw.querySelector('button');
      const tr = ind ? getComputedStyle(ind).transform : '';
      const m = /matrix\(([^)]+)\)/.exec(tr);
      const tx = m ? Number(m[1].split(',')[4]) : 0;
      const w = btn ? btn.getBoundingClientRect().width : 0;
      return JSON.stringify({mode: tx > (w / 2) ? 'work' : 'chat', tx, w});
    })()
    """

    def current_mode(self):
        """当前新建页选的是哪种模式；不在新建页返回 None"""
        if not self.ws:
            self.connect()
        try:
            return json.loads(self.ev(self._MODE_JS, timeout=6000)).get("mode")
        except Exception:
            return None

    def _trusted_click(self, selector: str, timeout: int = 8000) -> bool:
        """用 CDP 派发真实鼠标事件。

        侧边栏那几个入口是 div + React 事件，element.click() 实测没反应，
        必须走 Input.dispatchMouseEvent 才会触发。
        """
        return self._click_rect(
            "(() => {"
            f"const e = document.querySelector({json.dumps(selector)});"
            "if (!e) return '';"
            "const r = e.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});"
            "})()", timeout=timeout)

    def _click_rect(self, js: str, timeout: int = 8000) -> bool:
        """js 返回 {x,y} 的 JSON 就点那儿；返回空串表示没找到"""
        rect = self.ev(js, timeout=timeout)
        if not rect:
            return False
        try:
            pos = json.loads(rect)
        except Exception:
            return False
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": pos["x"], "y": pos["y"],
                "button": "left", "clickCount": 1,
            }, timeout=timeout / 1000)
            time.sleep(0.15)
        return True

    # ---------- 模型选择 ----------

    _MODEL_CHIP = '[data-testid="chat_input_action_model"]'
    # The composer can be editable before its model control has mounted. A
    # missing or covered control returns no coordinates and dispatches no event.
    _MODEL_POINT = r"""(() => {
      if ([...document.querySelectorAll('[role="dialog"],[role="alertdialog"],[aria-modal="true"],[role="menu"]')]
          .some(e => e.offsetWidth && e.offsetHeight)) return '';
      for (const el of document.querySelectorAll(__CHIP__)) {
        if (el.disabled || el.getAttribute('aria-disabled') === 'true' ||
            el.getAttribute('aria-busy') === 'true' || !(el.innerText || '').trim()) continue;
        const r = el.getBoundingClientRect(), style = getComputedStyle(el);
        if (r.width <= 0 || r.height <= 0 || style.visibility !== 'visible' || style.opacity === '0') continue;
        const x = Math.round(r.x + r.width / 2), y = Math.round(r.y + r.height / 2);
        if (el.contains(document.elementFromPoint(x, y))) return JSON.stringify({x, y});
      }
      return '';
    })()""".replace("__CHIP__", json.dumps(_MODEL_CHIP))

    # A modal model menu can make the entire composer pointer-inert. The only
    # safe outside click is on bare HTML under its own, verified trigger.
    _MODEL_OVERLAY = r"""(() => {
      const visible = e => {
        const r = e.getBoundingClientRect(), s = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && s.visibility === 'visible' && s.opacity !== '0';
      };
      if (document.body?.style.pointerEvents !== 'none' ||
          [...document.querySelectorAll('[role="dialog"],[role="alertdialog"],[aria-modal="true"]')].some(visible))
        return '';
      const chips = [...document.querySelectorAll(__CHIP__)].filter(visible);
      const menus = [...document.querySelectorAll('[role="menu"]')].filter(visible);
      if (chips.length !== 1 || menus.length !== 1) return '';
      const trigger = chips[0].closest('[aria-expanded="true"][aria-controls]');
      if (!trigger?.id || document.getElementById(trigger.getAttribute('aria-controls')) !== menus[0] ||
          menus[0].getAttribute('aria-labelledby') !== trigger.id) return '';
      const r = chips[0].getBoundingClientRect();
      const x = Math.round(r.x + r.width / 2), y = Math.round(r.y + r.height / 2);
      return document.elementFromPoint(x, y) === document.documentElement ? JSON.stringify({x,y}) : '';
    })()""".replace("__CHIP__", json.dumps(_MODEL_CHIP))

    def current_model(self) -> str:
        if not self.ws:
            self.connect()
        return (self.ev(f"(() => {{const e = document.querySelector('{self._MODEL_CHIP}');"
                        "return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim() : '';})()",
                        timeout=6000) or "")

    @staticmethod
    def _model_name(chip):
        # Some work-mode chips show a separate automatic reasoning setting.
        # Keep the stand-alone model named 自动 intact, including in _SEND_JS.
        return re.sub(r"\s+(最高|极高|高|中|低|自动)$", "", chip.strip())

    # A mode switch can reuse a real model's first line (e.g. 专家). Keep a
    # null marker for diagnostics; it cannot match a name at click time.
    _MODEL_ROWS = r"""[...document.querySelectorAll('[role="menuitem"]')]
      .filter(e => e.getClientRects().length && !e.disabled &&
                   e.getAttribute('aria-disabled') !== 'true')
      .map(el => {
        const text = (el.innerText || '').trim();
        const redirect = /(?:(?:升级|切换|跳转)(?:到|至|为|成)?|转[到至入向]|进入|前往)工作模式/;
        return {el, name:redirect.test(text.replace(/\s+/g, '')) ? null : text.split('\n')[0].trim()};
      })
      .filter(i => i.name === null || (i.name && !/^(推理强度|思考强度|最高$|极高$|高$|中$|低$)/.test(i.name)))"""

    def _dismiss_model_overlay(self):
        """Only click outside a verified, already-open model menu."""
        return self._click_rect(self._MODEL_OVERLAY)

    def _close_model_menu(self):
        for event in ("keyDown", "keyUp"):
            self._call("Input.dispatchKeyEvent", {
                "type": event, "windowsVirtualKeyCode": 27,
                "key": "Escape", "code": "Escape"}, timeout=6)
        self._dismiss_model_overlay()

    def _open_model_menu(self, timeout=6):
        if not self.ws:
            self.connect()
        deadline = time.monotonic() + timeout
        while not self._click_rect(self._MODEL_POINT):
            if self.ev(self._MODEL_OVERLAY, timeout=5000, read_only=True):
                break  # The model menu is already open. Do not toggle it.
            left = deadline - time.monotonic()
            if left <= 0:
                raise CDPError("找不到可操作的模型菜单，请等待控件加载或检查遮挡")
            time.sleep(min(.2, left))
        # Never toggle the menu again while waiting for its rows.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.4)
            items = self.ev(self._MODEL_ROWS + ".map(i => i.name)", timeout=5000, read_only=True)
            if isinstance(items, list) and items:
                names = [name for name in items if name is not None]
                if names:
                    return names
                self._close_model_menu()
                raise CDPError("模型菜单只有切换到工作模式的入口，未点击")
        self._close_model_menu()
        raise CDPError("没有读到模型菜单选项")

    def list_models(self) -> list:
        """各项首行是模型完整名，后续价格和促销行不属于名称。"""
        items = self._open_model_menu()
        self._close_model_menu()
        return items

    def select_model(self, name: str, timeout: int = 10, exact=False) -> dict:
        """只复用完整名称相符的模型。前缀必须在菜单中唯一。"""
        name = (name or "").strip()
        if not name:
            raise CDPError("模型名不能为空")
        before = self._model_name(self.current_model())
        if before == name:
            return {"model": before, "changed": False}

        items = self._open_model_menu(max(3, timeout // 2))
        matches = [i for i in items if i == name]
        if not matches and not exact:
            matches = [i for i in items if i.startswith(name)]
        if len(matches) != 1:
            self._close_model_menu()
            raise CDPError("模型名称不存在或不唯一，请使用完整名称。可选模型为 " + "、".join(items))
        want = matches[0]
        if before == want:
            self._close_model_menu()
            return {"model": before, "changed": False}
        script = """((want) => {
          const hits = (__ROWS__).filter(i => i.name === want);
          if (hits.length !== 1) return '';
          const e = hits[0].el;
          e.scrollIntoView({block:'nearest', inline:'nearest', behavior:'instant'});
          const r = e.getBoundingClientRect();
          const x = Math.round(r.x + r.width/2), y = Math.round(r.y + r.height/2);
          return e.contains(document.elementFromPoint(x,y)) ? JSON.stringify({x,y}) : '';
        })(__NAME__)""".replace("__ROWS__", self._MODEL_ROWS).replace("__NAME__", json.dumps(want))
        if not self._click_rect(script):
            self._close_model_menu()
            raise CDPError("无法确认目标模型选项，未点击")
        time.sleep(0.8)
        after = self._model_name(self.current_model())
        if after != want:
            if self.ev("""[...document.querySelectorAll('[role=dialog][data-testid=settings_modal] iframe[title=订阅]')]
                       .some(f => f.getClientRects().length && new URL(f.src, location.href).pathname === '/member/subscription') ? 'subscription' : ''""",
                       timeout=3000, read_only=True) == "subscription":
                raise CDPError("选择模型时出现订阅提示，未发送。请核对账号权限和实际可选模型")
            raise CDPError(f"选模型没生效：期望「{want}」，chip 仍显示「{after}」")
        return {"model": after, "changed": True, "before": before}

    # ---------- 输入区胶囊：执行环境 / 权限 / 项目 ----------

    _ENV_CHIP = '[data-testid="chat_input_action_mode"]'
    _PERM_LABELS = ("始终询问", "按需确认", "全部允许")
    _PERM_ALIASES = {
        "ask": "始终询问", "confirm": "始终询问", "始终询问": "始终询问",
        "auto": "按需确认", "ondemand": "按需确认", "按需确认": "按需确认",
        "all": "全部允许", "allow": "全部允许", "全部允许": "全部允许",
    }
    _ENV_ALIASES = {
        "local": "本地电脑", "本地": "本地电脑", "本地电脑": "本地电脑",
        "cloud": "云电脑", "云": "云电脑", "云电脑": "云电脑",
        "本地运行": "本地电脑", "云端运行": "云电脑",
    }

    # Older clients use a dedicated environment chip. Newer releases put a
    # labelled button in the composer toolbar. Use the exact same visible
    # control for selection, readback, and the last check at the send button.
    _ENV_CONTROL = r"""(() => {
      const norm = e => (e.innerText || '').replace(/\s+/g,' ').trim();
      const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
      const aliases = {'本地运行':'本地电脑', '云端运行':'云电脑', '本地电脑':'本地电脑', '云电脑':'云电脑'};
      const old = [...document.querySelectorAll(__LEGACY__)].filter(visible);
      const toolbar = '[data-testid=chat_input] [data-testid=config-action-toolbar] button[aria-haspopup=menu]';
      const modern = [...document.querySelectorAll(toolbar)].filter(
        b => visible(b) && Object.prototype.hasOwnProperty.call(aliases, norm(b)));
      const controls = [...new Set([...old, ...modern])];
      if (controls.length !== 1) return {};
      const chip = controls[0], label = norm(chip);
      const env = Object.prototype.hasOwnProperty.call(aliases, label) ? aliases[label] : label;
      return {chip, env, legacy:old.includes(chip)};
    })()""".replace("__LEGACY__", json.dumps(_ENV_CHIP))

    _ENV_POINT = r"""((want) => {
      const {chip, env, legacy} = __CONTROL__;
      if (!chip || !env || chip.disabled || chip.getAttribute('aria-disabled') === 'true') return '';
      let e = chip;
      const trigger = chip.closest('[aria-controls]') || chip;
      if (!want) {
        if (trigger.getAttribute('aria-expanded') === 'true') return '';
      } else {
        const id = trigger.getAttribute('aria-controls');
        const menu = id ? document.getElementById(id) : null;
        if ((!legacy || id) && (!menu || menu.getAttribute('role') !== 'menu' ||
            trigger.getAttribute('aria-expanded') === 'false')) return '';
        const labels = want === '云电脑' ? ['云电脑','云端运行','在云端运行'] :
                       want === '本地电脑' ? ['本地电脑','本地运行','在本地电脑运行'] : [want];
        const rows = [...(menu || document).querySelectorAll('[role=menuitem]')].filter(item => {
          if (!item.getClientRects().length || item.getAttribute('aria-disabled') === 'true' ||
              item.disabled || (menu && item.closest('[role=menu]') !== menu)) return false;
          const text = (item.innerText || '').trim();
          const first = text.split('\n')[0].trim();
          return labels.some(name => first === name ||
            (legacy && text.replace(/\s+/g,' ').trim() === '工作任务 ' + name));
        });
        if (rows.length !== 1) return '';
        e = rows[0];
      }
      const r = e.getBoundingClientRect(), x = Math.round(r.x+r.width/2), y = Math.round(r.y+r.height/2);
      return r.width && r.height && e.contains(document.elementFromPoint(x,y)) ? JSON.stringify({x,y}) : '';
    })(__WANT__)""".replace("__CONTROL__", _ENV_CONTROL)

    def _menus(self, role: str = "menuitem") -> list:
        raw = self.ev(
            f"JSON.stringify([...document.querySelectorAll('[role=\"{role}\"]')]"
            ".filter(e => e.offsetParent !== null)"
            ".map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim()))",
            timeout=6000)
        try:
            return json.loads(raw) if raw else []
        except Exception:
            return []

    def _click_item(self, want: str, role: str = "menuitem", contains: bool = False) -> str:
        """点菜单里匹配 want 的那一项，返回它的文本；没找到返回空串"""
        js = ("(() => {"
              f"const want = {json.dumps(want)};"
              f"const rows = [...document.querySelectorAll('[role=\"{role}\"]')]"
              ".filter(e => e.offsetParent !== null);"
              "const hit = rows.find(e => {"
              "  const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();"
              f"  return {'t.includes(want)' if contains else 't.startsWith(want)'};"
              "});"
              "if (!hit) return '';"
              "const r = hit.getBoundingClientRect();"
              "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
              " y: Math.round(r.y + r.height / 2),"
              " t: (hit.innerText || '').replace(/\\s+/g, ' ').trim()});"
              "})()")
        raw = self.ev(js, timeout=6000)
        if not raw:
            return ""
        try:
            pos = json.loads(raw)
        except Exception:
            return ""
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": pos["x"], "y": pos["y"],
                "button": "left", "clickCount": 1,
            }, timeout=6)
            time.sleep(0.15)
        return pos.get("t", "")

    def current_env(self) -> str:
        if not self.ws:
            self.connect()
        return self.ev(self._ENV_CONTROL + ".env || ''", timeout=6000, read_only=True) or ""

    def _perm_chip_js(self, action: str = "rect") -> str:
        labels = json.dumps(list(self._PERM_LABELS))
        if action == "text":
            return ("(() => {"
                    f"const labels = {labels};"
                    "const hit = [...document.querySelectorAll('button')]"
                    ".find(e => labels.includes((e.innerText || '').trim())"
                    " && e.offsetParent !== null);"
                    "return hit ? (hit.innerText || '').trim() : '';})()")
        return ("(() => {"
                f"const labels = {labels};"
                "const hit = [...document.querySelectorAll('button')]"
                ".find(e => labels.includes((e.innerText || '').trim())"
                " && e.offsetParent !== null);"
                "if (!hit) return '';"
                "const r = hit.getBoundingClientRect();"
                "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
                " y: Math.round(r.y + r.height / 2)});})()")

    def current_permission(self) -> str:
        if not self.ws:
            self.connect()
        return (self.ev(self._perm_chip_js("text"), timeout=6000) or "")

    def set_permission(self, name: str, timeout: int = 15) -> dict:
        """切权限档位：ask/始终询问、auto/按需确认、all/全部允许。

        只在新建页有这排胶囊；已有会话里找不到就直接说清楚，不静默跳过。
        """
        key = (name or "").strip()
        want = self._PERM_ALIASES.get(key.lower(), key)
        if want not in self._PERM_LABELS:
            raise CDPError(f"未知权限档位: {name!r}（可用 ask / auto / all，"
                           f"或直接写 始终询问 / 按需确认 / 全部允许）")
        if not self.ws:
            self.connect()
        before = self.current_permission()
        if not before:
            raise CDPError("界面上没有权限胶囊（新对话页才有），已有会话里改不了")
        if before == want:
            return {"permission": before, "changed": False}

        rect = self.ev(self._perm_chip_js(), timeout=6000)
        if not rect:
            raise CDPError("点不到权限胶囊")
        pos = json.loads(rect)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": pos["x"], "y": pos["y"],
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.15)

        deadline = time.monotonic() + max(4, timeout)
        hit = ""
        while time.monotonic() < deadline and not hit:
            time.sleep(0.4)
            hit = self._click_item(want, "menuitem")
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6)
            raise CDPError(f"权限菜单里没有「{want}」")

        time.sleep(0.6)
        after = self.current_permission()
        if after != want:
            raise CDPError(f"权限没切成：期望「{want}」，chip 仍显示「{after}」")
        return {"permission": after, "changed": True, "before": before}

    def set_env(self, name: str, timeout: int = 90) -> dict:
        """切执行环境：local/云电脑。切云电脑要等实例起来，所以超时给得宽。"""
        key = (name or "").strip()
        want = self._ENV_ALIASES.get(key.lower(), key)
        if not want:
            raise CDPError("执行环境不能为空（local / cloud / 设备名）")
        if not self.ws:
            self.connect()
        # The mode toggle can finish animating before the work toolbar is
        # mounted. Never click again after dispatching the menu opener.
        point = self._ENV_POINT.replace("__WANT__", "null")
        ready_by = time.monotonic() + min(15, timeout)
        dismissed = False
        while True:
            before = self.current_env()
            if before == want:
                self._dismiss_model_overlay()
                return {"env": before, "changed": False}
            if before and self._click_rect(point):
                break
            if not dismissed:
                dismissed = self._dismiss_model_overlay()
            left = ready_by - time.monotonic()
            if left <= 0:
                raise CDPError("没有找到可操作的执行环境控件，请核对工作模式及遮挡")
            time.sleep(min(.3, left))
        deadline = time.monotonic() + 15
        hit = False
        target = self._ENV_POINT.replace("__WANT__", json.dumps(want))
        while time.monotonic() < deadline and not hit:
            time.sleep(0.5)
            hit = self._click_rect(target)
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6)
            raise CDPError(f"执行环境菜单里没有「{want}」")

        deadline = time.monotonic() + timeout
        after = self.current_env()
        while time.monotonic() < deadline and after != want:
            time.sleep(1.5)
            after = self.current_env()
        if after != want:
            raise CDPError(f"执行环境没切过去：期望「{want}」，chip 仍显示「{after}」。"
                           f"切云电脑可能要几十秒，可以稍后手动看一眼")
        return {"env": after, "changed": True, "before": before}

    def current_project(self) -> str:
        if not self.ws:
            self.connect()
        return (self.ev(
            "(() => {const b = [...document.querySelectorAll('button')]"
            ".find(e => ['项目'].includes((e.innerText || '').trim())"
            " && e.offsetParent !== null);"
            "return b ? (b.innerText || '').trim() : '';})()", timeout=6000) or "")

    def set_project(self, name: str, timeout: int = 15) -> dict:
        """新建页上给这条任务挑一个项目（侧边栏那套项目分组）。"""
        want = (name or "").strip()
        if not want:
            raise CDPError("项目名不能为空")
        if not self.ws:
            self.connect()
        before = self.current_project()
        if before == want:
            return {"project": before, "changed": False}
        rect = self.ev(
            "(() => {const b = [...document.querySelectorAll('button')]"
            ".find(e => ['项目'].includes((e.innerText || '').trim())"
            " && e.offsetParent !== null);"
            "if (!b) return '';"
            "const r = b.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});})()", timeout=6000)
        if not rect:
            raise CDPError("界面上没有「项目」胶囊（新建页才有），已有会话里改不了")
        pos = json.loads(rect)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": pos["x"], "y": pos["y"],
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.15)

        deadline = time.monotonic() + max(4, timeout)
        hit = ""
        while time.monotonic() < deadline and not hit:
            time.sleep(0.4)
            hit = self._click_item(want, "option")
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6)
            raise CDPError(f"项目列表里没有以「{want}」开头的项")
        time.sleep(0.8)
        return {"project": hit, "changed": True, "before": before}

    def ensure_new_page(self, mode: str = "work", wait: int = 25) -> dict:
        """确保停在一个指定模式的「新建」页上。

        工作模式 = 新工作任务（独立的办公任务，带文档编辑器和工具链），
        对话模式 = 新对话。已存在的会话不走这里——它的类型是自带的。
        """
        mode = (mode or "work").strip().lower()
        if mode not in ("work", "chat"):
            raise CDPError(f"未知模式: {mode!r}（只支持 work / chat）")
        if not self.ws:
            self.connect()

        cur = self.ev("location.href", timeout=6000) or ""
        on_new = cur.rstrip("/").endswith("/chat") and conv_id_from_url(cur) is None
        if on_new and self.current_mode() == mode:
            return {"mode": mode, "url": cur, "reused": True}

        tid = "create_office_task_button" if mode == "work" else "create_conversation_button"
        if not on_new:
            self._trusted_click(f'[data-testid="{tid}"]')
            deadline = time.monotonic() + max(5, wait)
            while time.monotonic() < deadline:
                time.sleep(0.6)
                try:
                    href = self.ev("location.href", timeout=5000, read_only=True) or ""
                except CDPError:
                    continue
                if href.rstrip("/").endswith("/chat"):
                    break

        # 落到了新建页但模式不对，点胶囊切一下
        if self.current_mode() != mode:
            label = "工作" if mode == "work" else "对话"
            self.ev(
                "(() => {"
                "const sw = document.querySelector('[data-testid=\"conversation-mode-switch\"]');"
                "if (!sw) return 'no-switch';"
                f"const b = [...sw.querySelectorAll('button')].find(x => (x.innerText || '').trim() === '{label}');"
                "if (!b) return 'no-btn'; b.click(); return 'ok';"
                "})()", timeout=8000)
            time.sleep(0.8)

        if self.current_mode() != mode:
            raise CDPError(f"切到{mode}模式失败，客户端界面可能改版了")
        url = self.ev("location.href", timeout=6000, read_only=True)
        if not url or not url.rstrip("/").endswith("/chat"):
            raise CDPError("未进入新建页，已停止发送")
        return {"mode": mode, "url": url}

    # ---------- 附件上传 ----------

    _ATTACHMENT_NAMES_JS = r"""(() => {
      const el = document.querySelector('[data-testid="chat_input"]');
      if (!el) return [];
      const cards = [...el.querySelectorAll(
        '[data-testid="attachment_area"] [data-testid="attachment_file_item"]')];
      if (cards.length) return cards.map(c =>
        (c.querySelector('[data-testid="message_nested_content_file_name"]')?.innerText || '').trim());
      const lines = [];
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        const e = n.parentElement;
        if (e.closest('[contenteditable],textarea,[data-testid="chat_input_input"]')) continue;
        if (e.getClientRects().length && getComputedStyle(e).visibility === 'visible')
          lines.push(...n.textContent.split(/\r?\n/).map(s => s.trim()));
      }
      return lines;
    })()"""

    def attach_files(self, paths, wait: int = 20, conversation_id=None, cancel_check=None) -> dict:
        """把本地文件塞进输入框的附件区。

        实测：客户端有两个隐藏的 input[type=file]，其中
        [data-testid="upload-file-input"] 是给对话用的（multiple，accept 覆盖
        文档/图片/音频/代码）。CDP 的 DOM.setFileInputFiles 可以直接给它赋值，
        不弹系统文件选择框，也不需要拖拽。

        返回 accepted 列表和界面上的附件数量，数量对不上就抛错——
        不能出现"函数返回成功但附件没进去"。
        """
        paths = [os.path.abspath(str(p)) for p in (paths or []) if p]
        missing = [p for p in paths if not os.path.exists(p)]
        if missing:
            raise CDPError(f"附件不存在: {', '.join(missing)}")
        if not paths:
            return {"attached": [], "count": 0}
        if not self.ws:
            self.connect()

        doc = self._call("DOM.getDocument", {"depth": 0}, timeout=15)
        root = ((doc.get("result") or {}).get("root") or {}).get("nodeId")
        if not root:
            raise CDPError("拿不到 DOM 根节点，客户端可能还没加载完")
        node = self._call("DOM.querySelector", {
            "nodeId": root,
            "selector": '[data-testid="upload-file-input"]',
        }, timeout=15)
        node_id = (node.get("result") or {}).get("nodeId")
        if not node_id:
            raise CDPError("找不到上传用的 file input（[data-testid=upload-file-input]），"
                           "客户端界面可能改版了")

        def displayed_names():
            shown = self.ev(self._ATTACHMENT_NAMES_JS, timeout=5000, read_only=True)
            if isinstance(shown, str):
                shown = shown.splitlines()
            if not isinstance(shown, list):
                raise CDPError("未能核对输入区附件")
            return Counter(line.strip() for line in shown if line.strip())

        before = displayed_names()
        self._check_cancel(cancel_check)
        if conversation_id is not None:
            self._require_empty_input(allow_skill=self.last_capabilities.get("skill"))
            self._checked_conversation(conversation_id)
        self._call("DOM.setFileInputFiles", {"files": paths, "nodeId": node_id},
                   timeout=30)

        # 在同一帧按文件名精确计数。已有附件、同名少一份、只命中后缀均不能通过。
        deadline = time.monotonic() + max(5, wait)
        wanted = Counter(os.path.basename(p) for p in paths)
        pending = wanted
        while time.monotonic() < deadline:
            time.sleep(0.8)
            self._check_cancel(cancel_check)
            if conversation_id is not None:
                self._checked_conversation(conversation_id)
            try:
                pending = wanted - (displayed_names() - before)
            except CDPError:
                continue
            if not pending:
                break
        if pending:
            raise CDPError(f"附件没挂上：{', '.join(sorted(pending.elements()))}。"
                           f"可能格式不在客户端 accept 列表里，或上传被拒")
        return {"attached": paths, "count": len(paths)}

    # ---------- 产物文件 ----------

    _ART_EXT = (".md", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
                ".pdf", ".csv", ".txt", ".html", ".png", ".jpg", ".jpeg",
                ".svg", ".json", ".zip") + MEDIA_EXT

    # 右侧面板里的文件名/路径藏在属性里，实测是绝对路径：
    #   data-file-name="C:/Users/xx/Doubao/chats/2026-11-25/new-chat-1/xxx.md"
    _ART_JS = r"""
    (() => {
      const attrs = ['data-file-name', 'download', 'title', 'data-path'];
      const found = Object.create(null);
      const root = document.querySelector('[data-testid="right-panel-container"]')
                || document.querySelector('[data-testid="samantha_layout_right_side"]');
      // Newer desktops attach the local path to a button in the reply itself.
      // Never inspect buttons from other messages or arbitrary answer text.
      const answerId = __ANSWER_ID__;
      const scan = Array.from(root?.querySelectorAll('*') || []);
      if (answerId) {
        const rows = Array.from(document.querySelectorAll('[data-testid=message_content]'))
          .filter(e => e.closest('[data-message-id]')?.dataset.messageId === answerId && !e.closest('.justify-end'));
        if (rows.length === 1) {
          for (const btn of rows[0].querySelectorAll('button[aria-label]')) {
            const value = btn.getAttribute('aria-label');
            const path = value.match(/[A-Za-z]:[\\/][^"'<>|?*\r\n]+$/);
            if (path) found[path[0].replace(/\\/g, '/')] = 1;
          }
        }
      }
      scan.forEach(e => {
        for (const a of attrs) {
          const v = e.getAttribute(a);
          if (!v) continue;
          const m = v.match(/[A-Za-z]:[\\/][^"'<>|?*\n]+/);
          if (m) found[m[0].replace(/\\/g, '/')] = 1;
        }
      });
      return JSON.stringify(Object.keys(found));
    })()
    """

    def _snapshot_chats(self) -> dict:
        """记下今天产物目录里已有哪些文件（path -> mtime）。

        兜底扫描是根据目录猜产物的，不设基线会把别的会话今天写的文件
        算到这一轮头上（实测踩过：new-chat-4、new-chat-7 的旧产物全被带回）。
        """
        root = self._chats_root()
        snap = {}
        if not os.path.isdir(root):
            return snap
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.lower().endswith(self._ART_EXT):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    snap[os.path.normcase(p)] = os.path.getmtime(p)
                except OSError:
                    continue
        return snap

    @staticmethod
    def _chats_root() -> str:
        return os.path.join(os.path.expanduser("~"), "Doubao", "chats",
                            time.strftime("%Y-%m-%d"))

    # ---------- 选项面板（工作模式反问澄清时出现） ----------

    _OPTIONS_JS = """
    (() => {
      const fs = document.querySelector('[class*="interaction-options"]');
      if (!fs) return '';
      const sec = fs.closest('section') || fs.parentElement;
      const text = sec.innerText || '';
      const head = (text.split('\\n')[0] || '').trim();
      const rows = [...fs.querySelectorAll('label')].map((l, i) => {
        const lines = (l.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
        const title = lines.find(s => !/^\\d+$/.test(s)) || '';
        const idx = lines.find(s => /^\\d+$/.test(s)) || String(i + 1);
        const desc = lines[lines.indexOf(title) + 1] || '';
        return {index: +idx, title: title, desc: desc};
      }).filter(r => r.title);
      const first = fs.querySelector('input');
      const m = text.match(/(\\d+)\\s*\\/\\s*(\\d+)/);
      return JSON.stringify({
        question: head,
        multi: first ? first.type === 'checkbox' : false,
        step: m ? (m[1] + '/' + m[2]) : '',
        choices: rows,
      });
    })()
    """

    def choices(self) -> dict:
        """当前页上有没有选项面板；有就返回 {question, choices}"""
        if not self.ws:
            self.connect()
        raw = self.ev(self._OPTIONS_JS, timeout=8000, read_only=True)
        if not raw:
            return {}
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return {}
        if not data or not data.get("choices"):
            return {}
        return data

    def _match_choice(self, data: dict, want: str):
        want = str(want).strip()
        if not want:
            return None
        if want.isdigit():
            hits = [c for c in data["choices"] if c["index"] == int(want)]
            if not hits:
                raise CDPError(f"当前题目没有序号 {want}，未提交自定义答案")
        else:
            hits = [c for c in data["choices"] if c["title"] == want]
            if not hits:
                hits = [c for c in data["choices"] if c["title"].startswith(want)]
        if len(hits) > 1:
            raise CDPError("有多个选项匹配，请使用唯一的序号或完整标题")
        return hits[0] if hits else None

    def _click_label(self, index: int) -> bool:
        pos = self.ev(
            "(() => {"
            "const fs = document.querySelector('[class*=\"interaction-options\"]');"
            "if (!fs) return '';"
            "const ls = [...fs.querySelectorAll('label')].filter(e => "
            "(e.innerText || '').split('\\n').some(s => s.trim() && !/^\\d+$/.test(s.trim())));"
            f"const l = ls[{index - 1}];"
            "if (!l) return '';"
            "const r = l.getBoundingClientRect();"
            "if (!r.width || !r.height || !l.contains(document.elementFromPoint("
            "r.x + r.width / 2, r.y + r.height / 2))) return '';"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});"
            "})()", timeout=6000)
        if not pos:
            return False
        p = json.loads(pos)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": p["x"], "y": p["y"],
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.2)
        return True

    def _click_nav(self, labels) -> str:
        """点面板上的导航按钮（下一个/提交…），返回点中的 aria 或文本"""
        pos = self.ev(
            "(() => {"
            "const fs = document.querySelector('[class*=\"interaction-options\"]');"
            "const sec = fs.closest('section') || fs.parentElement;"
            f"const want = {json.dumps(list(labels))};"
            "const hit = [...sec.querySelectorAll('button')].find(b => {"
            "  if (b.offsetParent === null || b.disabled) return false;"
            "  const key = (b.getAttribute('aria-label') || '') + ' '"
            "    + ((b.innerText || '').replace(/\\s+/g, ' ').trim());"
            "  return want.some(w => key.includes(w));"
            "});"
            "if (!hit) return '';"
            "const r = hit.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2),"
            " k: (hit.getAttribute('aria-label') || hit.innerText || '').trim()});"
            "})()", timeout=6000)
        if not pos:
            return ""
        p = json.loads(pos)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": p["x"], "y": p["y"],
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.2)
        return p.get("k", "")

    def _verify_panel(self, cid, expected, cancel_check):
        self._check_cancel(cancel_check)
        self._checked_conversation(cid)
        current = self.choices()
        self._checked_conversation(cid)
        if not current:
            raise CDPError("选项面板已消失，未继续操作")
        if turn.panel_key(current) != turn.panel_key(expected):
            self._needs_choice(current, cid)

    def pick_choice(self, choice, cancel_check=None, expected_panel=None) -> dict:
        """选选项，返回 {picked, mode}。

        面板有两种：
          - 单选（radio）：点 label 立刻发出去，没有确认按钮
          - 多选（checkbox，可能是「第 3/4 题」这种问卷）：勾完再点「下一个」或提交
        choice 支持序号/标题前缀，多选用逗号分隔（"1,3"）。
        """
        self._check_cancel(cancel_check)
        cid = self._resume()
        data = self.choices()
        self._checked_conversation(cid)
        if not data:
            raise CDPError("当前页面没有选项面板（可能已经选过或还没弹出来）")
        if expected_panel and turn.panel_key(data) != turn.panel_key(expected_panel):
            self._needs_choice(data, cid)
        wants = [x.strip() for x in str(choice).replace("，", ",").split(",") if x.strip()]
        if not wants:
            raise CDPError("choice 不能为空")

        def prepare(picked):
            # 选择可能直接提交，必须在点击前保存基线。
            nodes = self._nodes()
            ctx = self.turn_context
            if (ctx.get("question_id") or ctx.get("question_hash") or ctx.get("after_choice")):
                if not turn.observe(dict(ctx), nodes)[0]:
                    raise CDPError("当前题目不属于原任务或消息尚未加载，未点击")
            before = turn.baseline(nodes)
            before["picked_hash"] = turn.fingerprint(picked)
            self._verify_panel(cid, data, cancel_check)
            self.turn_context["after_choice"] = before
            self.turn_context.pop("answer_id", None)
            self._save_turn()

        hits, missing = [], []
        for w in wants:
            h = self._match_choice(data, w)
            (hits.append(h) if h else missing.append(w))
        if missing:
            # 一个都对不上且只给了一项 → 当成自定义描述
            if len(wants) == 1 and not data.get("multi"):
                prepare(wants[0])
                text = self._choose_custom(wants[0], cid, data, cancel_check)
                return {"picked": text, "mode": "custom"}
            titles = "、".join(f'{c["index"]}{c["title"]}' for c in data["choices"])
            raise CDPError(f"没有「{'、'.join(missing)}」。可选：{titles}")
        if not data.get("multi") and len(hits) > 1:
            raise CDPError("这是单选面板，只能选一个")

        if len({h["index"] for h in hits}) != len(hits):
            raise CDPError("请勿重复选择同一选项")
        picked = "、".join(h["title"] for h in hits)
        prepare(picked)
        for h in hits:
            self._verify_panel(cid, data, cancel_check)
            # 题面序号可能不连续，点击应按与读题一致的 DOM 顺序定位。
            if not self._click_label(data["choices"].index(h) + 1):
                raise CDPError(f"点不到选项 {h['index']}{h['title']}")

        if not data.get("multi"):
            # 单选：点完就发走了，等面板变化即可
            pass
        else:
            # 多选：勾完要点「下一个」/「提交」
            self._verify_panel(cid, data, cancel_check)
            nav = self._click_nav(["下一个", "提交", "完成", "确定", "发送"])
            if not nav:
                raise CDPError(
                    "多选面板里没找到「下一个/提交」按钮，先把选项勾上了，"
                    "但发不出去。把这一刻的界面发我，我补按钮选择器")

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            time.sleep(0.5)
            self._check_cancel(cancel_check)
            self._checked_conversation(cid)
            now = self.choices()
            if turn.panel_key(now) != turn.panel_key(data):
                return {"picked": picked, "mode": "multi" if data.get("multi") else "single"}
        raise StillRunning("选择后尚未确认面板变化，请先续等，避免重复点击",
                           progress=self.task_state(), conversation_id=cid)

    def _choose_custom(self, text: str, cid, panel, cancel_check) -> str:
        """选项都不合适时，用面板底部的「自定义描述」输入框回答。

        这个框和主输入框不是同一个元素，结构也没 testid，所以按
        textarea / 文本框 / contenteditable 里带「自定义」提示的那个找。
        """
        rect = self.ev("""(() => {
          const fs = document.querySelector('[class*="interaction-options"]');
          const sec = fs ? (fs.closest('section') || fs.parentElement) : null;
          if (!sec) return '';
          const all = [...sec.querySelectorAll('textarea, input[type="text"], [contenteditable="true"]')]
            .filter(e => e.offsetParent !== null);
          if (!all.length) return '';
          const hint = e => ((e.getAttribute('placeholder') || '') + ' '
            + (e.getAttribute('aria-label') || '') + ' '
            + (e.getAttribute('data-placeholder') || ''));
          const el = all.find(e => /自定义|其他|补充|描述/.test(hint(e))) || all[all.length - 1];
          const r = el.getBoundingClientRect();
          return JSON.stringify({x: Math.round(r.x + r.width / 2),
            y: Math.round(r.y + r.height / 2)});
        })()""", timeout=6000)
        if not rect:
            raise CDPError("没找到「自定义描述」输入框，也许这个面板不支持自由输入")
        p = json.loads(rect)
        self._verify_panel(cid, panel, cancel_check)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": p["x"], "y": p["y"],
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.15)
        time.sleep(0.4)
        self._verify_panel(cid, panel, cancel_check)
        self._call("Input.insertText", {"text": text})
        time.sleep(0.5)
        self.ev("""(() => {
          const ae = document.activeElement;
          if (!ae) return 'no';
          const t = ae.innerText || ae.value || '';
          ae.dispatchEvent(new InputEvent('input', {bubbles: true,
            cancelable: true, inputType: 'insertText', data: t}));
          ae.dispatchEvent(new Event('change', {bubbles: true}));
          return 'ok';
        })()""", timeout=6000)
        time.sleep(0.5)
        # 优先点面板里的发送/提交按钮，找不到就回车
        self._verify_panel(cid, panel, cancel_check)
        clicked = self._click_nav(["发送", "提交", "确定", "继续"])
        if not clicked:
            for t in ("keyDown", "char", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13, "key": "Enter",
                    "code": "Enter", "text": "\r", "unmodifiedText": "\r"},
                    timeout=6)
                time.sleep(0.12)
        time.sleep(1.0)
        self._checked_conversation(cid)
        if turn.panel_key(self.choices()) == turn.panel_key(panel):
            raise CDPError("自定义描述填了，但面板还在，可能没提交成功")
        return text

    def answer_choices(self, answers, timeout: int = 300, on_progress=None,
                       cancel_check=None, expected_panel=None) -> dict:
        """按顺序回答问卷。题目不符或答案不足时返回当前题，不继续点击。"""
        self._check_cancel(cancel_check)
        cid = self._resume()
        pending = [str(a) for a in (answers or [])]
        picked = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancel(cancel_check)
            self._checked_conversation(cid)
            panel = self.choices()
            if panel:
                if not pending:
                    self._needs_choice(panel, cid)
                picked.append(self.pick_choice(pending.pop(0), cancel_check=cancel_check,
                                               expected_panel=expected_panel or panel))
                expected_panel = None
                continue
            if expected_panel:
                raise CDPError("选项面板已消失，未继续操作")
            try:
                res = self._wait_reply(timeout=max(0, deadline - time.monotonic()),
                                       on_progress=on_progress, cancel_check=cancel_check)
            except NeedsChoice:
                if pending:
                    continue
                raise
            return {"picked": picked, "answer": res["answer"], "artifacts": res["artifacts"]}
        raise StillRunning("问卷还没答完就超时了", progress=self.task_state(),
                           conversation_id=cid)

    def _wait_reply(self, timeout: int = 300, cancel_check=None,
                    start: float = None, on_progress=None) -> dict:
        """选完后只等新出现的助手内容，等待到期仍未完成则抛出 StillRunning。"""
        self._check_cancel(cancel_check)
        self._resume()
        if "after_choice" not in self.turn_context:
            self.turn_context["after_choice"] = turn.baseline(self._nodes())
        if start is not None:
            timeout = max(0, start + timeout - time.time())
        return self._require_done(self._poll_turn(timeout, 2, cancel_check, on_progress))

    def task_state(self) -> dict:
        """读界面上的「还在跑吗」。

        工作模式不给聊天正文，只给一串步骤标签和一个「已处理 X 分 X 秒」计时器。
        实测计时器只在任务进行中出现，跑完就消失，所以拿它当唯一判据；
        不要去匹配「处理中」这类词——历史消息和侧边栏标题都可能带，会永远判成在跑。
        """
        if not self.ws:
            self.connect()
        raw = self.ev("""(() => {
          const box = document.querySelector('main') || document.body;
          const b = box.innerText || '';
          const m = b.match(/已处理\\s*(\\d+)\\s*分\\s*(\\d+)\\s*秒/);
          const secs = m ? (+m[1]) * 60 + (+m[2]) : null;
          const ph = (b.match(/继续处理任务中|正在写入文件|正在分析|正在生成/) || [''])[0];
          const brk = document.querySelector('[data-testid*="break_button"]');
          const brkVis = !!(brk && brk.offsetParent !== null
                           && brk.getBoundingClientRect().width > 16);
          return JSON.stringify({timer: m ? m[0] : '', seconds: secs, phase: ph,
                                 break_visible: brkVis});
        })()""", timeout=8000)
        try:
            st = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CDPError("客户端任务状态读取失败") from exc
        if not isinstance(st, dict) or "break_visible" not in st:
            raise CDPError("客户端任务状态不完整")
        # 计时器是最可靠的判据；有些版本在「继续处理任务中」阶段不显示计时器，
        # 但停止按钮还在，这时也算在跑，否则会误判成干完了。
        st["working"] = bool(st.get("timer") or st.get("break_visible"))
        st.setdefault("timer", "")
        st.setdefault("phase", "")
        st.setdefault("seconds", None)
        st.setdefault("break_visible", False)
        return st

    def collect_artifacts(self, since_ts: float = 0, limit: int = 20,
                          baseline: dict = None) -> list:
        """仅把能归属到本任务的文件计为产物。"""
        return collect_local(self, since_ts=since_ts, limit=limit, baseline=baseline)

    def _wait_not_working(self, sec: int = 6) -> bool:
        """等界面不再显示「已处理 X 分」且停止按钮消失——用来验证停止到底成没成"""
        deadline = time.monotonic() + sec
        calm = 0
        while time.monotonic() < deadline:
            time.sleep(0.8)
            st = self.task_state()
            busy = st.get("working") or st.get("break_visible")
            calm = 0 if busy else calm + 1
            if calm >= 2:
                return True
        return False

    def _composer_right_button(self) -> dict:
        """只有可见、未被遮挡且能确认身份的停止按钮才允许点击。"""
        pos = self.ev("""(() => {
          const buttons = [...document.querySelectorAll('[data-testid*="break_button"]')]
            .filter(e => e.offsetParent !== null && !e.disabled &&
                    e.getAttribute('aria-disabled') !== 'true' &&
                    e.getBoundingClientRect().width > 16);
          if (buttons.length !== 1) return '';
          const e = buttons[0], r = e.getBoundingClientRect();
          const x = Math.round(r.x + r.width / 2), y = Math.round(r.y + r.height / 2);
          if (!e.contains(document.elementFromPoint(x, y))) return '';
          return JSON.stringify({x, y, tid:e.getAttribute('data-testid'), kind:'break'});
        })()""", timeout=6000, read_only=True)
        return json.loads(pos) if pos else {}

    def _click_at(self, x: int, y: int) -> None:
        """在页面上发一次真鼠标点击（React 只认这种，JS 的 click() 常常不灵）"""
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": x, "y": y,
                "button": "left", "clickCount": 1}, timeout=6)
            time.sleep(0.15)

    def stop_generation(self) -> dict:
        """停止按钮消失时可能已完成。不按位置猜测，不向其他控件发送 Esc。"""
        if not self.ws:
            self.connect()
        btn = self._composer_right_button()
        if btn.get("kind") != "break":
            return {"stopped": False, "note": "没有确认正在生成的停止按钮，未点击"}
        self._click_at(btn["x"], btn["y"])
        return {"stopped": self._wait_not_working(8), "method": "break-button", "button": btn}

    def _checked_conversation(self, expected=None):
        conv = self.current_conversation()
        cid = conv.get("conversation_id") or ""
        url = conv.get("url")
        if expected == "" and url and not url.split("?")[0].split("#")[0].rstrip("/").endswith("/chat"):
            raise CDPError("当前窗口不在新建会话页，已停止发送")
        if expected is not None and cid != expected:
            raise CDPError("当前会话已切换，已停止本次操作，请返回目标会话后续等")
        return conv

    def _save_turn(self):
        if self.on_turn_update:
            self.on_turn_update()

    def _resume(self, conversation_id=None):
        if not self.ws:
            self.connect()
        ctx = self.turn_context
        target = ctx.get("conversation_id") or conversation_id
        if conversation_id and target != conversation_id:
            raise CDPError("目标会话与保存的任务不一致")
        if conversation_id:
            self.open_conversation(conversation_id)
        conv = self._checked_conversation(target)
        cid = conv.get("conversation_id")
        if not cid:
            raise CDPError("当前不是可确认的会话页")
        ctx["conversation_id"] = cid
        if "baseline" not in ctx:
            ctx["baseline"] = self._snapshot_chats()
        ctx.setdefault("started_at", time.time())
        self._art_baseline = ctx["baseline"]
        return cid

    @staticmethod
    def _check_cancel(cancel_check):
        if cancel_check and cancel_check():
            raise CancelledError("请求被调用方取消")

    def _send_once(self, question, cid, cancel_check, snapshot=True):
        self._check_cancel(cancel_check)
        self._checked_conversation(cid)
        before = self._nodes()
        self._checked_conversation(cid)
        self.last_artifacts = []
        self._art_baseline = self._snapshot_chats() if snapshot else {}
        ctx = self.turn_context
        for key in ("answer_id", "after_choice", "prior_hashes", "artifact_dirs"):
            ctx.pop(key, None)
        ctx.update(turn.baseline(before), baseline=self._art_baseline,
                   started_at=time.time(), conversation_id=cid, question_id="",
                   question_hash=turn.fingerprint(question), confirmed=False,
                   attachment_hashes=turn.attachment_hashes(self._attached_names()))
        self._save_turn()
        self._check_cancel(cancel_check)
        self._checked_conversation(cid)
        self._sending_to = cid
        self._send_cancel = cancel_check
        self._enter_attempted = False
        try:
            self._compose_and_send(question)
        except CDPError as e:
            if not self._enter_attempted:
                raise
            raise SendUnknown("发送回执中断，消息可能已发出，请先核对会话，勿重复发送", cid) from e
        finally:
            self._sending_to = None
            self._send_cancel = None

    @staticmethod
    def _needs_choice(panel, cid):
        raise NeedsChoice("需要先回答当前题目", question=panel.get("question", ""),
                          choices=panel["choices"], conversation_id=cid,
                          multi=panel.get("multi", False), step=panel.get("step", ""))

    def _poll_turn(self, timeout, poll, cancel_check, on_progress=None,
                   settle=0, sending=False, check=None, stable_seconds=15):
        """所有等待入口共享会话和消息检查。云文件额外使用调用方的正文校验。"""
        ctx = self.turn_context
        cid = ctx.get("conversation_id") or ""
        started = time.monotonic()
        early = sending and timeout == 0
        deadline = started + (20 if early else timeout)
        previous, stable_since, quiet, elapsed = None, started, 0, 0
        state, text, visible = {}, "", False
        observed_cid = cid
        conv = {}
        while True:
            try:
                conv = self._checked_conversation(observed_cid or None)
                current = conv.get("conversation_id") or ""
                # 新建页会经历 /chat → /chat/local_… → /chat/<正式 ID>。
                # 临时页上的气泡尚无稳定 ID，不能把它存成可恢复任务。
                if sending and not cid and current.startswith("local_"):
                    self._check_cancel(cancel_check)
                    if time.monotonic() >= min(deadline, started + 20):
                        break
                    time.sleep(0.25)
                    continue
                observed_cid = current
                if cancel_check and cancel_check():
                    if self.stop_on_cancel and cid and ctx.get("confirmed"):
                        try:
                            if (turn.observe(ctx, self._nodes())[0]
                                    and self.task_state().get("break_visible")):
                                self._checked_conversation(cid)
                                self.last_stop = self.stop_generation()
                        except Exception as exc:
                            self.last_stop = {"stopped": False, "error": str(exc)}
                    raise CancelledError("请求被调用方取消")
                nodes = self._nodes()
                panel = self.choices()
                dialog = self.blocking_dialog()
                after = self._checked_conversation(current or None)
                if not current and after.get("conversation_id"):
                    # 新建页在本次采样中获得了 ID。丢掉跨页样本，重读完整的一帧。
                    next_id = after["conversation_id"]
                    observed_cid = "" if next_id.startswith("local_") else next_id
                    if time.monotonic() >= deadline:
                        break
                    continue
            except CancelledError:
                raise
            except CDPError as exc:
                if sending and not ctx.get("confirmed"):
                    raise SendUnknown("发送后未能核对会话和消息，请勿重复发送", cid) from exc
                raise

            prior = (ctx.get("question_id"), ctx.get("answer_id"), ctx.get("confirmed"))
            visible, text = turn.observe(ctx, nodes) if current else (False, "")
            if visible and not cid:
                cid = ctx["conversation_id"] = current
            if prior != (ctx.get("question_id"), ctx.get("answer_id"), ctx.get("confirmed")):
                self._save_turn()
            if dialog:
                raise BlockedDialog("界面上有弹窗挡着：" + (dialog.get("text") or "")[:80],
                                    dialog=dialog, conversation_id=cid)
            bound = ctx.get("question_hash") or ctx.get("question_id") or ctx.get("after_choice")
            if panel and panel.get("choices") and (visible or not bound):
                self._needs_choice(panel, cid)
            now = time.monotonic()
            elapsed = round(now - started, 1)
            if text != previous:
                stable_since, previous = now, text
                quiet = 0
            if check is not None:
                if visible and text and check(text):
                    # 豆包有时先渲染完整命令输出，稍后才解锁下一次发送。
                    state = self.task_state()
                    self._checked_conversation(cid)
                    if not state.get("break_visible"):
                        return dict(ok=True, text=text, reason="", seconds=elapsed)
                elif text and now - stable_since >= stable_seconds:
                    return dict(ok=False, text=text, reason="stable", seconds=elapsed)
            elif visible or not sending:
                state = self.task_state()
                if visible and nodes and nodes[-1].get("media_pending"):
                    # 生成服务会先发一条含预计时间的回执，停止按钮消失后素材仍在排队。
                    state = dict(state, working=True, phase="正在等待生成的媒体", media_pending=True)
                self._checked_conversation(cid)
                if on_progress:
                    try:
                        on_progress(state)
                    except Exception:
                        pass
                quiet = quiet + 1 if visible and not state.get("working") else 0
                if early and visible:
                    break
                if quiet >= 3 and now - stable_since >= settle:
                    arts = self._turn_artifacts(cid)
                    media_ready = False
                    if not (text.strip() or arts) and ctx.get("answer_id") and any(
                            n.get("media") and turn.message_id(n) == ctx["answer_id"] for n in nodes):
                        from .rich import collect_rich
                        media_ready = bool(collect_rich(self, cid, ctx["answer_id"]).get("media"))
                    if text.strip() or arts or media_ready:
                        # 文件面板和正文不在同一次 CDP 读取内。交付前复核归属和流式尾部。
                        still_visible, final = turn.observe(ctx, self._nodes())
                        self._checked_conversation(cid)
                        if not still_visible or final != text:
                            quiet, visible, text = 0, False, ""
                            if time.monotonic() >= deadline:
                                break
                            continue
                        return dict(status="done", answer=self._extract_reply(text, ""),
                                    artifacts=arts, progress=state, conversation_id=cid,
                                    conversation_title=conv.get("title"), waited=elapsed)

            if now >= deadline or (sending and not ctx.get("confirmed") and elapsed >= 20):
                break
            time.sleep(min(max(0.1, poll), deadline - now))

        if ctx.get("question_hash") and not (ctx.get("confirmed") or ctx.get("question_id")):
            raise SendUnknown("未确认本轮新增的提问气泡，请先核对会话，勿重复发送", cid)
        if check is not None:
            return dict(ok=False, text=text, reason="timeout", seconds=elapsed)
        arts = self._turn_artifacts(cid) if visible and not early else []
        return dict(status="running", answer=text, artifacts=arts, progress=state,
                    conversation_id=cid, conversation_title=conv.get("title"), waited=elapsed)

    def _turn_artifacts(self, cid):
        self._checked_conversation(cid)
        ctx = self.turn_context
        self.last_artifacts = self.collect_artifacts(
            since_ts=ctx["started_at"], baseline=ctx["baseline"])
        self._checked_conversation(cid)
        return self.last_artifacts

    @staticmethod
    def _require_done(result):
        if result["status"] != "done":
            raise StillRunning("尚未确认任务完成，请使用 doubao_wait 继续等",
                               progress=result["progress"], artifacts=result["artifacts"],
                               conversation_id=result["conversation_id"], answer=result["answer"])
        return result

    def wait_for_answer(self, conversation_id: str = None, timeout: int = 600,
                        poll: int = 2, on_progress=None, cancel_check=None) -> dict:
        """只续等已保存的轮次，未指定轮次时跟踪当前会话最后一条用户消息。"""
        self._check_cancel(cancel_check)
        self._resume(conversation_id)
        return self._poll_turn(timeout, poll, cancel_check, on_progress)

    # ---------- 核心：发消息 ----------

    _INPUT_SEL = ('document.querySelector(\'[data-testid="chat_input_input"]\')'
                  ' || document.querySelector(\'[contenteditable="true"]\')')

    def _focus_input(self) -> str:
        """把光标放进输入框（要落到里面那个 ProseMirror，不是外层壳）。

        外层 data-testid 的节点常常不可编辑，对壳调 focus() 没用，
        insertText 会静默丢掉 —— 所以要先找到里面 contenteditable 的那个节点。
        顺带把光标移到末尾，避免接着已有的字。
        """
        return self.ev(f"""(() => {{
          const el = {self._INPUT_SEL};
          if (!el) return 'no-el';
          const t = el.querySelector('[contenteditable="true"]') || el;
          t.focus();
          const r = document.createRange();
          r.selectNodeContents(t);
          r.collapse(false);
          const s = window.getSelection();
          s.removeAllRanges();
          s.addRange(r);
          return document.activeElement === t ? 'ok' : 'unfocused';
        }})()""")

    def _compose_and_send(self, question: str) -> None:
        """等空输入框就绪 → 聚焦输入 → 核对正文 → 只派发一次发送动作。

        新建页刚跳过来时 tiptap 编辑器还没挂载，这时候 insertText 会直接丢掉，
        所以塞完必须回读一次，空了就再塞。
        """
        ready = False
        for _ in range(40):
            if self.ev(f"(() => !!{self._INPUT_SEL})()", timeout=4000):
                ready = True
                break
            time.sleep(0.25)
        if not ready:
            raise CDPError("输入框一直没出现")

        # 用户草稿和上次未发送的文字都留在原处，避免拼接或覆盖。
        self._check_cancel(self._send_cancel)
        self._checked_conversation(self._sending_to)
        self._require_empty_input(allow_skill=self.last_capabilities.get("skill"))

        got = 0
        for _ in range(3):
            self._checked_conversation(self._sending_to)
            if self._focus_input() != "ok":
                time.sleep(0.4)
                continue
            time.sleep(0.4)
            self._check_cancel(self._send_cancel)
            self._checked_conversation(self._sending_to)
            self._call("Input.insertText", {"text": question})
            time.sleep(0.5)
            got = self.ev(f"""(() => {{
              const el = {self._INPUT_SEL};
              return el ? (el.innerText || '').trim().length : 0;
            }})()""") or 0
            if got:
                break
            time.sleep(0.5)
        if not got:
            raise CDPError("文字没能放进输入框")

        time.sleep(0.4)

        # 关键：派发 input 事件，让前端框架感知。
        # 少了这步，React 内部状态不更新，回车时它认为输入框是空的。
        ok = self.ev(f"""
        (() => {{
          const el = {self._INPUT_SEL};
          if (!el) return 'no-el';
          const txt = el.innerText || el.textContent || '';
          el.dispatchEvent(new InputEvent('input', {{
            bubbles: true, cancelable: true,
            inputType: 'insertText', data: txt
          }}));
          el.dispatchEvent(new Event('change', {{bubbles: true}}));
          return 'ok:' + txt.length;
        }})()
        """)
        if not str(ok).startswith("ok:"):
            raise CDPError(f"输入事件派发失败: {ok}")

        time.sleep(1.0)

        # 回车前再聚焦一次：新建页加载时焦点经常跑回 body，
        # 那时按 Enter 什么也不会发生（实测文字会一直留在框里）。
        if self._focus_input() != "ok":
            raise CDPError("输入框已失去焦点，已停止发送")
        time.sleep(0.2)

        # 路由加载可能在输入期间补齐旧历史。以按回车前的最后一帧为准。
        latest = turn.baseline(self._nodes())
        if self._sending_to and not latest["prior_ids"]:
            raise CDPError("已有会话的历史消息尚未加载，无法核对发送基线，已停止发送")
        if latest["prior_ids"] != self.turn_context.get("prior_ids") or (
                latest.get("prior_hashes") != self.turn_context.get("prior_hashes")):
            self.turn_context.pop("prior_hashes", None)
            self.turn_context.update(latest)
            self._save_turn()
        self._check_cancel(self._send_cancel)
        self._checked_conversation(self._sending_to)
        if self.last_capabilities:
            from .capabilities import verify_capabilities
            verify_capabilities(self, cancel_check=self._send_cancel, **self.last_capabilities)
            self._checked_conversation(self._sending_to)
        self._check_cancel(self._send_cancel)
        args = dict(cid=self._sending_to, question=question,
                    skill=self.last_capabilities.get("skill"), files=self._attached_names(),
                    model=(self.last_model or {}).get("model"), env=(self.last_env or {}).get("env"))
        # 把会话、焦点、正文和点击放在同一次页面执行里，避免核对后才切页。
        self._enter_attempted = True
        action = self.ev(self._SEND_JS.replace("__ARGS__", json.dumps(args)))
        if action == "clicked":
            return
        errors = {
            "disabled": "发送按钮不可用，未发送，已保留输入内容",
            "conversation_changed": "发送前会话已切换，未点击",
            "login_required": "客户端提示登录，未发送",
            "draft_changed": "发送前输入框内容或焦点已变化，未发送",
            "attachments_changed": "发送前附件发生变化，未发送",
            "settings_changed": "发送前模型或执行环境已变化，未发送",
        }
        if action in errors:
            self._enter_attempted = False
            raise CDPError(errors[action])
        if action != "absent":
            raise SendUnknown("未获得发送按钮状态，请核对会话，勿重复发送", self._sending_to)
        self._enter_attempted = False
        self._check_cancel(self._send_cancel)
        self._checked_conversation(self._sending_to)
        self._enter_attempted = True
        for t in ("keyDown", "keyUp"):
            self._call("Input.dispatchKeyEvent", {
                "type": t,
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
                "key": "Enter",
                "code": "Enter",
                "text": "\r",
                "unmodifiedText": "\r",
            })
            time.sleep(0.12)

    _ATTACHED_JS = """[...document.querySelectorAll(
      '[data-testid="chat_input"] :is([data-attachment-id],[data-file-name],[data-testid="chat_input_attachment_item"],' +
      '[data-testid="attachment_area"] [data-testid="attachment_file_item"],' +
      '[data-testid="attachment_area"] [data-testid="carousel-item"])'
    )].some(e => e.getClientRects().length)"""

    _SEND_JS = r"""(({cid,question,skill,files,model,env}) => {
      const path = location.pathname.replace(/\/+$/, '');
      if (path !== (cid ? '/chat/' + cid : '/chat')) return 'conversation_changed';
      if (__LOGIN__) return 'login_required';
      const el = document.querySelector('[data-testid="chat_input_input"]');
      if (!el || !el.contains(document.activeElement)) return 'draft_changed';
      const copy = el.cloneNode(true);
      const tag = copy.querySelector('.node-mention[contenteditable=false]');
      if (skill && tag?.textContent.trim() === skill) tag.remove();
      copy.querySelectorAll('.ProseMirror-widget').forEach(e => e.remove());
      const norm = s => (s || '').replace(/\s+/g, '');
      if (copy.querySelector('.node-mention') || !norm(question) ||
          norm(copy.textContent) !== norm(question)) return 'draft_changed';
      const chip = tid => (document.querySelector('[data-testid="' + tid + '"]')?.innerText || '')
                           .replace(/\s+/g, ' ').trim();
      if ((model && chip('chat_input_action_model').replace(/\s+(最高|极高|高|中|低|自动)$/, '') !== model) ||
          (env && (__ENV_CONTROL__).env !== env)) return 'settings_changed';
      if (files.length) {
        const names = __ATTACHMENT_NAMES__;
        const cards = document.querySelectorAll(
          '[data-testid="chat_input"] [data-testid="attachment_area"] [data-testid="attachment_file_item"]');
        if (cards.length && cards.length !== files.length) return 'attachments_changed';
        for (const name of files) {
          const i = names.indexOf(name);
          if (i < 0) return 'attachments_changed';
          names.splice(i, 1);
        }
      } else if (__ATTACHED__) return 'attachments_changed';
      const box = document.querySelector('[data-testid=chat_input]');
      const button = box?.querySelector('[data-testid=chat_input_send_button]');
      if (!button) return 'absent';
      if (!button.offsetWidth || button.disabled || button.getAttribute('aria-disabled') === 'true')
        return 'disabled';
      button.click();
      return 'clicked';
    })(__ARGS__)""".replace("__ENV_CONTROL__", _ENV_CONTROL).replace("__LOGIN__", _LOGIN_JS).replace(
        "__ATTACHMENT_NAMES__", _ATTACHMENT_NAMES_JS).replace("__ATTACHED__", _ATTACHED_JS)

    def _attached_names(self):
        return [os.path.basename(p) for p in (self.last_attachments or {}).get("attached", [])]

    def _require_empty_input(self, allow_skill=None):
        safe = self.ev("""(({skill, files}) => {
          if (__LOGIN__) return 'login_required';
          if (!files.length && (__ATTACHED__)) return false;
          const box = document.querySelector('[data-testid=chat_input_input]');
          const el = box?.querySelector('[contenteditable=true]') || box;
          if (!el) return false;
          const copy = el.cloneNode(true);
          const tag = copy.querySelector('.node-mention[contenteditable=false]');
          if (skill && tag?.textContent.trim() === skill) tag.remove();
          return !(copy.textContent || '').trim() &&
                 !copy.querySelector('.node-mention,img:not(.ProseMirror-separator),video,[data-attachment-id]');
        })(__ARGS__)""".replace("__LOGIN__", self._LOGIN_JS).replace(
            "__ATTACHED__", self._ATTACHED_JS).replace("__ARGS__", json.dumps(
                dict(skill=allow_skill, files=self._attached_names()))), read_only=True)
        if safe == "login_required":
            raise CDPError("客户端提示登录，已停止发送")
        if safe is not True:
            raise CDPError("输入框中已有草稿、附件或尚未就绪，已保留原内容并停止发送")

    def ask(self, question: str, timeout: int = 300,
            wait_settle: int = 6, conversation_id: str = None,
            cancel_check=None, mode: str = None,
            model: str = None, files=None,
            env: str = None, permission: str = None, project: str = None,
            on_progress=None, workbench="", skill="", reasoning="", web_search=None,
            strategy="", preferred=None, exact_model=False,
            verify_models=None, allow_fast_fallback=False) -> str:
        """
        发一条消息并等待回复

        question: 要问的内容
        timeout:  最长等待秒数，0 表示仅确认发送并通过 StillRunning 返回会话。
        wait_settle: 捕获到响应后再等几秒，让流式输出结束
        conversation_id: 指定会话 ID；给了就先切过去再发，
                         不传则在当前会话里发（新会话由豆包自己创建）
        cancel_check: 可选的无参回调，返回 True 表示调用方已取消。
                      发送前和等待回复时检查，已开始的回车事件不会重放。
        mode: 新建时用哪种模式，"work"（办公任务，默认）或 "chat"（对话）。
              给了 conversation_id 就忽略它——既有会话的类型是自带的。
        model: 可选，模型名（如「豆包 2.1 Pro」「DeepSeek V4.1 Flash」「自动」）。
               给了就在发送前点开模型菜单选一次，选不中直接报错，不猜。
        files: 可选，本地文件路径列表，先作为附件塞进输入框再提问
               （图片/PDF/Word/Excel/代码等，格式以客户端的 accept 列表为准）
        env: 新建时选择执行环境，已有会话要求与指定的 "local" / "cloud" 或设备名相符。
        permission: 可选，权限档位 "ask" / "auto" / "all"。只在新建页有效。
        project: 可选，把这条任务归到哪个项目下。只在新建页有效。
        """
        if not self.ws:
            self.connect()

        from .capabilities import select_capabilities

        if model and (strategy or preferred is not None):
            raise CDPError("显式模型与选模策略不能同时指定")
        self._check_cancel(cancel_check)
        self.last_capabilities = {}
        self.last_model = None
        self.last_attachments = None
        self.last_env = None
        if workbench and (conversation_id or mode != "work"):
            raise CDPError("工作台只可用于新建工作任务")
        # 指定会话：先切过去，再走原来的发送流程
        if conversation_id:
            self.open_conversation(conversation_id)
        elif mode:
            active_workbench = self.ev("""(() => {
              if (!location.pathname.replace(/\\/$/, '').endsWith('/chat')) return '';
              return document.querySelector('[data-testid=current-workbench-chip]')?.innerText?.trim() || '';
            })()""", read_only=True)
            if active_workbench and active_workbench != workbench:
                raise CDPError("当前新建页已有其他工作台，请先退出工作台")
            active_skill = self.ev("""(() => {
              if (location.pathname.replace(/\\/$/, '') !== '/chat') return '';
              return document.querySelector('[data-testid=skill_input_exit_button]')?.innerText?.trim() || '';
            })()""", read_only=True)
            if isinstance(active_skill, str) and active_skill and (active_skill != skill or mode != "chat"):
                raise CDPError("当前输入框已有其他技能，请先退出该技能")
            if not active_workbench and not (isinstance(active_skill, str) and active_skill):
                self.ensure_new_page(mode)

        expected = conversation_id or ("" if mode else None)
        cid = self._checked_conversation(expected).get("conversation_id") or ""

        self._require_empty_input()
        if workbench:
            self.last_capabilities.update(select_capabilities(
                self, workbench=workbench, cancel_check=cancel_check))
            self._checked_conversation(cid)
        # 这几项都是新建页上的胶囊，顺序有讲究：项目会改工作目录，
        # 环境可能换一台机器，权限跟着环境走，模型最后按当前环境再挑。
        if project and not conversation_id:
            self.last_project = self.set_project(project)
        if env and conversation_id:
            expected_env = self._ENV_ALIASES.get(env.strip().lower(), env.strip())
            active_env = self.current_env()
            self._checked_conversation(cid)
            if not active_env or active_env != expected_env:
                raise CDPError("已有会话执行环境不匹配或无法核实，已停止发送")
            self.last_env = {"env": active_env, "changed": False}
        elif env:
            self.last_env = self.set_env(env)
        if permission and not conversation_id:
            self.last_permission = self.set_permission(permission)

        if strategy or preferred is not None:
            from .routing import for_send
            self._checked_conversation(cid)
            decision = for_send(self.list_models(), strategy or "auto", question, preferred,
                                verify_models, allow_fast_fallback and mode == "chat")
            if not decision["ok"]:
                raise CDPError(decision["error"])
            model = decision["model"]
            self.turn_context["routing"] = decision
            exact_model = True
        if model:
            self._checked_conversation(cid)
            self.last_model = self.select_model(model, exact=True) if exact_model else self.select_model(model)
        if skill or reasoning or web_search is not None:
            self._checked_conversation(cid)
            self.last_capabilities.update(select_capabilities(
                self, skill=skill, reasoning=reasoning, web_search=web_search, cancel_check=cancel_check))
        if self.last_capabilities:
            self.turn_context["capabilities"] = self.last_capabilities
        if model:
            self.turn_context["model"] = self.last_model["model"]
        if self.last_env:
            self.turn_context["env"] = self.last_env

        if files:
            self._checked_conversation(cid)
            self.last_attachments = self.attach_files(files, conversation_id=cid, cancel_check=cancel_check)

        if not self.ev(f"!!({self._INPUT_SEL})", read_only=True):
            raise CDPError("找不到输入框，客户端界面可能未就绪或是登录页")
        self._send_once(question, cid, cancel_check)
        result = self._poll_turn(timeout, 2, cancel_check, on_progress,
                                 settle=wait_settle, sending=True)
        return self._require_done(result)["answer"]

    def ask_until(self, question: str, check, timeout: int = 240,
                  poll: float = 2.0, stable_seconds: float = 15.0,
                  cancel_check=None) -> dict:
        """发一条消息，等回复正文满足 check(text) 就立刻返回。

        给「云电脑取文件」这类有明确预期内容的追问用：内容够不够、对不对由
        check 判，不靠界面上的计时器。云电脑消息头上会挂「已处理 X 分 X 秒」，
        ask() 里按 working 判「是否跑完」那套可能一直被它骗着。

        check(text) 返回 True 即算拿到；check 里抛异常会原样传出去（快速失败，
        比如文件不存在就不用干等到超时）。

        返回 {"ok": bool, "text": str, "seconds": float, "reason": ""|"stable"|"timeout"}
          ok=False 的两种情形：timeout 超时；stable 正文已经 stable_seconds 没变了
          但 check 仍不成立（多半是模型没照做/输出被截断，调用方决定要不要重问）。
        中途遇到选项面板 / 模态弹窗照旧抛 NeedsChoice / BlockedDialog。
        """
        if not self.ws:
            self.connect()
        cid = self._checked_conversation(self.turn_context.get("conversation_id"))
        self._send_once(question, cid.get("conversation_id") or "", cancel_check, snapshot=False)
        return self._poll_turn(timeout, poll, cancel_check, sending=True, check=check,
                               stable_seconds=stable_seconds)

    _NODES_JS = r"""
    (() => {
      // 保留空的用户气泡和占位块，以免把它们前面的旧回复当作末条。
      let rows = [...document.querySelectorAll('[data-testid="message_content"]')];
      if (!rows.length)
        rows = [...document.querySelectorAll('[data-testid="message_text_content"]')];
      return JSON.stringify(rows.map((el, i) => {
        const contents = el.matches('[data-testid="message_text_content"]') ? [el] :
                         [...el.querySelectorAll('[data-testid="message_text_content"]')];
        const parts = contents.map(b => b.innerText || b.textContent || '').filter(Boolean);
        const t = parts.join('\n');
        const owner = el.closest('[data-message-id]');
        const id = owner ? owner.getAttribute('data-message-id') : '';
        const role = el.closest('.justify-end') ? 'user' : 'assistant';
        const media = role === 'assistant' && !!el.querySelector('img,video');
        const items = [...el.querySelectorAll(
          '[data-testid="message_attachment_grid"] [data-testid="attachment_file_item"]')];
        const attachment_names = items.map(item =>
          (item.querySelector('[data-testid="message_nested_content_file_name"]')?.innerText || '').trim());
        const media_card = role === 'assistant' &&
          !!el.querySelector('video,[data-testid=message_video_content],[data-testid=message_image_content]');
        return {id, role, t, i, len:t.length, media, media_card,
                attachment_names, attachment_count:items.length};
      }));
    })()
    """

    def _nodes(self) -> list:
        """读取有序气泡。读取失败不等同于空白页，不能作发送基线。"""
        cur = self.ev(self._NODES_JS, read_only=True)
        try:
            rows = json.loads(cur)
        except (ValueError, TypeError) as exc:
            raise CDPError("消息列表读取失败") from exc
        if not isinstance(rows, list) or not all(isinstance(n, dict) for n in rows):
            raise CDPError("消息列表格式不正确")
        for node in rows:
            node["media_pending"] = (node.get("role") == "assistant" and not node.get("media_card")
                                     and turn.generation_notice(node.get("t")))
        return rows

    def _read_latest(self) -> str:
        """读当前 DOM 里最后一条消息正文（内部用）"""
        nodes = self._nodes()
        if not nodes:
            return ""
        return max(nodes, key=lambda n: n["i"])["t"]

    @staticmethod
    def _norm(text: str) -> str:
        """去掉所有空白，用于提问气泡的比对"""
        return re.sub(r"\s+", "", text or "")

    @classmethod
    def _pick_answer(cls, nodes, question):
        """返回 (回答文本, 是否已看到本轮提问气泡)。

        兼容旧调用方的纯文本辅助函数，不能判断重复发送。实际发送与续等使用 turn.observe。
        """
        q = cls._norm(question)
        if not q:
            return "", False

        users = [n for n in nodes if n.get("role", "user") == "user"]
        marks = [n for n in users if cls._norm(n["t"]) == q]
        if not marks:
            # 长问题在界面上可能带少量前缀/后缀，退化为「包含且长度接近」
            marks = [n for n in users
                     if len(q) >= 8 and q in cls._norm(n["t"])
                     and len(cls._norm(n["t"])) <= len(q) + 30]
        if not marks:
            return "", False

        qi = max(n["i"] for n in marks)
        # 不再要求长度 > 20：短回答（"收到"）同样是合法结果；
        # 元信息节点已经被 message_text_content 选择器排除。
        after = [n for n in nodes if n["i"] > qi]
        if not after or any(n.get("role", "assistant") != "assistant" for n in after):
            return "", True
        return max(after, key=lambda n: n["i"])["t"], True

    _META_EXACT = {"免费", "复制", "分享", "重新生成", "点赞", "踩"}

    @staticmethod
    def _extract_reply(full_text: str, question: str) -> str:
        """剥掉尾部元信息，留下正文。

        只从末尾往前剥（最多 6 行），不做全文过滤——
        否则正文里恰好以「今天」「昨天」开头的一行会被误删。
        """
        lines = full_text.replace("\r\n", "\n").split("\n")
        q = question.strip()

        # 去掉开头的元信息（外层容器的「共用时 5 分 7 秒」在头部）与重复提问
        head = 0
        while lines and head < 3:
            s = lines[0].strip()
            if not s:
                lines.pop(0)
                head += 1
                continue
            if s.startswith("共用时") or s == q:
                lines.pop(0)
                head += 1
                continue
            break

        # 再从尾部往前剥（最多 6 行），不碰正文中间的内容
        removed = 0
        while lines and removed < 6:
            s = lines[-1].strip()
            if not s:
                lines.pop()
                continue
            if (s.startswith("共用时") or s.startswith("今天 ")
                    or s.startswith("昨天 ") or s in DoubaoCDP._META_EXACT):
                lines.pop()
                removed += 1
                continue
            break

        return "\n".join(lines).strip("\n") or full_text.strip("\r\n")


# ---------- 便捷函数 ----------

def ask(question: str, timeout: int = 300) -> str:
    """一行调用"""
    with DoubaoCDP() as db:
        return db.ask(question, timeout=timeout)


def status() -> dict:
    return DoubaoCDP().status()


def launch_client(port: int = None) -> bool:
    """启动客户端并带 CDP 端口"""
    try:
        from . import instances, runtime
        selected = runtime.port_number(port)
        isolated = instances.requires_verification()
        if isolated and (selected == DEFAULT_CDP_PORT or selected != runtime.port_number()):
            return False
        return bool(instances.launch(selected, isolated=isolated).get("ok"))
    except Exception:
        return False


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        q = " ".join(sys.argv[1:])
    else:
        q = "用一句话介绍你自己"
    print("问:", q)
    print("答:", ask(q))
