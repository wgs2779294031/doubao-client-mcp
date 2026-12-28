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
import json
import os
import re
import tempfile
import time
import subprocess

import requests
from websocket import create_connection
from websocket import (WebSocketConnectionClosedException,
                       WebSocketTimeoutException)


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
      - 没正文的占位块直接丢掉（客户端会把滚远的老消息正文卸载）；
      - limit>0 只留最近这么多条，0 表示全量；
      - 单条超过 max_chars 截断并标记，max_chars=0 不截断。
    抽成纯函数是为了能脱开客户端单测。
    """
    ordered = sorted(msgs, key=lambda m: m.get("top", 0))
    with_text = [m for m in ordered if (m.get("text") or "").strip()]
    picked = with_text[-limit:] if limit and limit > 0 else with_text
    out = []
    clipped = 0
    for m in picked:
        text = (m.get("text") or "").strip()
        if max_chars and len(text) > max_chars:
            text = text[:max_chars] + "…（已截断）"
            clipped += 1
        out.append({"role": m.get("role", "assistant"), "text": text,
                    "message_id": m.get("id", ""),
                    "kind": m.get("kind", "text"),
                    "from": m.get("from", "dom")})
    return {"scanned": len(ordered), "with_text": len(with_text),
            "clipped": clipped, "messages": out}


class CDPError(RuntimeError):
    pass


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
_RECONNECT_SAFE = ("Runtime.evaluate", "Page.captureScreenshot", "Page.navigate")


class DoubaoCDP:
    """连接豆包客户端"""

    def __init__(self, port: int = DEFAULT_CDP_PORT, timeout: int = 60):
        self.port = port
        self.timeout = timeout
        self.ws = None
        self._mid = 0
        self._page_url = None
        # 最近一次 ask 的副产物，给上层拼返回值用
        self.last_artifacts = []
        self.last_attachments = None
        self.last_stop = None
        self.last_env = None
        self.last_permission = None
        self.last_project = None
        self._art_baseline = {}

    # ---------- 连接管理 ----------

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def is_alive(self) -> bool:
        """CDP 端口是否可用"""
        try:
            requests.get(f"{self.base}/json/version", timeout=3,
                         proxies={"http": None, "https": None})
            return True
        except Exception:
            return False

    def _find_chat_target(self):
        """找聊天主页面"""
        tabs = requests.get(f"{self.base}/json", timeout=8,
                            proxies={"http": None, "https": None}).json()
        # 优先 chat 页面
        for t in tabs:
            if t.get("type") != "page":
                continue
            url = t.get("url", "")
            if "doubao-chat" in url:
                return t
        raise CDPError("未找到 doubao-chat 页面，客户端主界面可能未加载")

    def connect(self):
        if not self.is_alive():
            raise CDPError(
                f"CDP 端口 {self.port} 不可用。\n"
                f"请用以下参数启动豆包客户端：\n"
                f'  "{CLIENT_EXE}" --remote-debugging-port={self.port}'
            )
        target = self._find_chat_target()
        self._page_url = target.get("url")
        try:
            # suppress_origin=True：握手时不发 Origin 头。
            # Chromium 111+ 只校验带 Origin 的连接，豆包内核 147 连
            # http://127.0.0.1:9222 这个自身 origin 都拒绝（实测 403），
            # 只有不带 Origin 才能过——所以不需要 --remote-allow-origins 参数。
            self.ws = create_connection(
                target["webSocketDebuggerUrl"],
                timeout=self.timeout,
                suppress_origin=True,
            )
        except Exception as e:
            if "403" in str(e):
                raise CDPError(
                    "WebSocket 被 Chromium 拒绝（403）。确认连接时使用 "
                    "suppress_origin=True；若仍失败，启动参数临时加 "
                    f"--remote-allow-origins=http://127.0.0.1:{self.port}"
                )
            raise
        return self

    def close(self):
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *a):
        self.close()

    # ---------- CDP 基础调用 ----------

    def _call(self, method: str, params: dict = None, timeout: int = 90,
              _retry: bool = True) -> dict:
        if not self.ws:
            raise CDPError("未连接，先调用 connect()")
        self._mid += 1
        mid = self._mid
        payload = json.dumps({"id": mid, "method": method, "params": params or {}})
        try:
            self.ws.send(payload)
        except Exception as e:
            if self._can_reconnect(method, e, _retry):
                self._reconnect()
                return self._call(method, params, timeout, _retry=False)
            raise CDPError(f"CDP 发送失败（{method}）: {type(e).__name__}: {e}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = json.loads(self.ws.recv())
            except Exception as e:
                # 以前这里 break 后静默返回 {}，上层把 None 当成「没有消息」，
                # 于是一路空转到超时，真实原因全丢。现在直接抛出。
                # 但连接断了（客户端重启/页面刷新）不算死局：只读方法重连后重试一次。
                if self._can_reconnect(method, e, _retry):
                    self._reconnect()
                    return self._call(method, params, timeout, _retry=False)
                raise CDPError(f"CDP 读取失败（{method}）: {type(e).__name__}: {e}")
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CDPError(f"CDP 返回错误（{method}）: {msg['error']}")
                return msg
        raise CDPError(f"CDP 无响应（{method}，等待 {timeout}s）")

    @staticmethod
    def _looks_like_drop(e: Exception) -> bool:
        """这个异常是不是「连接没了」，而不是「等太久」或普通错误。"""
        if isinstance(e, WebSocketTimeoutException):
            return False
        if isinstance(e, (WebSocketConnectionClosedException, ConnectionError,
                          BrokenPipeError, OSError)):
            return True
        # websocket-client 老版本没有专门的类，靠文案兜底
        s = str(e).lower()
        return any(k in s for k in ("already closed", "connection closed",
                                    "broken pipe", "connection reset"))

    def _can_reconnect(self, method: str, err: Exception, retry: bool) -> bool:
        return bool(retry and method in _RECONNECT_SAFE
                    and self._looks_like_drop(err))

    def _reconnect(self) -> None:
        """CDP 连接断了就重连（重新找 doubao-chat 目标，页面可能已经换了）"""
        try:
            self.close()
        except Exception:
            pass
        self.connect()

    def ev(self, expr: str, await_p: bool = False, timeout: int = 60000):
        """执行 JS，返回值"""
        r = self._call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_p,
            "timeout": timeout,
        })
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
        r = self._call("Page.captureScreenshot", {"format": "png"}, timeout=15000)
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
            t = self._find_chat_target()
            info["page_url"] = t.get("url")
            self.connect()
            info["title"] = self.ev("document.title")
            info["has_input"] = bool(self.ev(
                "document.querySelectorAll('[contenteditable=\"true\"]').length"))
            body = self.ev("(document.body.innerText||'').slice(0,300)")
            info["logged_in"] = bool(body) and "登录" not in (body or "")[:150]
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
        href = self.ev("location.href", timeout=8000) or ""
        title = self.ev("document.title", timeout=8000) or ""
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
        deadline = time.time() + max(3, int(wait))
        while time.time() < deadline:
            time.sleep(0.6)
            try:
                href = self.ev("location.href", timeout=5000) or ""
                if cid not in href:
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

        if conv_id_from_url(self.ev("location.href", timeout=8000) or "") == cid:
            return self.current_conversation()

        # 1) 点侧边栏
        try:
            self.ev(self._CLICK_CONV_JS.replace("__CID__", cid), timeout=8000)
        except CDPError:
            pass
        if self._wait_conv(cid, wait):
            return self.current_conversation()

        # 2) 会话不在侧边栏时，先试 CDP 层导航
        try:
            self._call("Page.navigate",
                       {"url": f"doubao://doubao-chat/chat/{cid}"}, timeout=15000)
        except CDPError:
            pass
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
        const bubble = e.querySelector('[data-testid="message_text_content"]');
        const dom = bubble ? (bubble.innerText || bubble.textContent || '') : '';
        const fib = fiberText(e, id);
        const text = fib.length > dom.length ? fib : dom;
        const r = e.getBoundingClientRect();
        out.push({
          id: id,
          role: (e.closest('.justify-end') ? 'user' : 'assistant'),
          top: Math.round(r.top - sr.top + sc.scrollTop),
          text: text,
          kind: text ? 'text' : 'other',
          from: fib.length > dom.length ? 'fiber' : (dom ? 'dom' : 'none')
        });
      });
      return JSON.stringify({
        sh: sc.scrollHeight, ch: sc.clientHeight,
        st: Math.round(sc.scrollTop), items: out
      });
    })()
    """

    def history(self, conversation_id: str = None, limit: int = 30,
                max_chars: int = 4000, settle: float = 0.28) -> dict:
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
        conv = self.current_conversation()

        scroller = "document.querySelector('[class*=\"v_list_scroller\"]')"
        # 只取最近 N 条时，从底部往上翻就够，别把整段历史都扫一遍
        want_all = not limit or limit <= 0
        if want_all:
            self.ev(f"(() => {{ const sc = {scroller}; if (sc) sc.scrollTop = 0; return 'ok'; }})()",
                    timeout=6000)
            time.sleep(max(settle, 0.6))

        seen = {}
        steps = 0
        for steps in range(600):
            raw = self.ev(self._MSG_COLLECT_JS, timeout=8000)
            if not raw:
                # 短会话没有虚拟列表，直接抓一次
                raw2 = self.ev("""(() => {
                  const out = [];
                  document.querySelectorAll('[data-testid="message_content"]').forEach(e => {
                    const id = e.getAttribute('data-message-id') || '';
                    if (!id) return;
                    const b = e.querySelector('[data-testid="message_text_content"]');
                    out.push({id: id,
                              role: (e.closest('.justify-end') ? 'user' : 'assistant'),
                              top: out.length,
                              text: b ? (b.innerText || b.textContent || '') : '',
                              kind: b ? 'text' : 'other'});
                  });
                  return JSON.stringify({sh: 0, ch: 0, st: 0, items: out});
                })()""", timeout=8000)
                raw = raw2
                if not raw:
                    break
            d = json.loads(raw)
            for it in d.get("items", []):
                old = seen.get(it["id"])
                # 同一 id 出现多次时留文字更全的那份（流式/折叠会变）
                if old is None or len(it.get("text") or "") > len(old.get("text") or ""):
                    seen[it["id"]] = it
            if not d.get("sh"):
                break
            if want_all:
                done = d["st"] + d["ch"] >= d["sh"] - 3
            else:
                # 多留 3 条余量，防止边界那两条重复/被裁；
                # 只数真正有文字的，占位块不算
                with_text = sum(1 for m in seen.values() if (m.get("text") or "").strip())
                done = with_text >= limit + 3 or d["st"] <= 3
            if done:
                break
            step = -0.85 if not want_all else 0.85
            self.ev(f"""(() => {{
              const sc = {scroller};
              if (sc) sc.scrollBy(0, Math.round(sc.clientHeight * {step}));
              return 'ok';
            }})()""", timeout=6000)
            time.sleep(settle)

        # 滚动条放回底部，别把用户晾在中间
        self.ev(f"""(() => {{
          const sc = {scroller};
          if (sc) sc.scrollTop = sc.scrollHeight;
          return 'ok';
        }})()""", timeout=6000)

        shaped = shape_history(list(seen.values()), limit=limit, max_chars=max_chars)
        return {"conversation_id": conv.get("conversation_id"),
                "title": conv.get("title"),
                "complete": want_all,
                "scanned": shaped["scanned"],
                "with_text": shaped["with_text"],
                "skipped": shaped["scanned"] - shaped["with_text"],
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
                "url": f"chrome://doubao-chat/chat/{route}"}, timeout=8000)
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
                    self._call("Page.navigate", {"url": before}, timeout=8000)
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
            }, timeout=timeout)
            time.sleep(0.15)
        return True

    # ---------- 模型选择 ----------

    _MODEL_CHIP = '[data-testid="chat_input_action_model"]'

    def current_model(self) -> str:
        if not self.ws:
            self.connect()
        return (self.ev(f"(() => {{const e = document.querySelector('{self._MODEL_CHIP}');"
                        "return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim() : '';})()",
                        timeout=6000) or "")

    def list_models(self) -> list:
        """列出模型菜单里的选项（打开菜单读一遍，然后 Esc 关掉）"""
        if not self.ws:
            self.connect()
        self._trusted_click(self._MODEL_CHIP)
        deadline = time.time() + 6
        items = []
        while time.time() < deadline:
            time.sleep(0.4)
            raw = self.ev(
                "JSON.stringify([...document.querySelectorAll('[role=\"menuitem\"]')]"
                ".filter(e => e.offsetParent !== null)"
                ".map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim()))",
                timeout=5000)
            try:
                items = json.loads(raw) if raw else []
            except Exception:
                items = []
            if items:
                break
        for t in ("keyDown", "keyUp"):
            self._call("Input.dispatchKeyEvent", {
                "type": t, "windowsVirtualKeyCode": 27,
                "key": "Escape", "code": "Escape"}, timeout=6000)
        # 「推理强度 最高」这类是同一菜单里的设置项，不是模型，别混进模型列表
        return [x for x in items if not x.startswith("推理强度")]

    def select_model(self, name: str, timeout: int = 10) -> dict:
        """按名字选模型，返回选完后的 chip 文本。

        菜单项是 [role="menuitem"]，innerText 形如
        「豆包 2.1 Pro 0.65x」「DeepSeek V4.1 Flash 限时优惠 0.01x」，
        所以用「以模型名开头」来匹配，不要求整串相等。
        """
        name = (name or "").strip()
        if not name:
            raise CDPError("模型名不能为空")
        if not self.ws:
            self.connect()

        before = self.current_model()
        if before.startswith(name):
            return {"model": before, "changed": False}

        # 打开菜单
        self._trusted_click(self._MODEL_CHIP)
        deadline = time.time() + max(3, timeout // 2)
        opened = False
        while time.time() < deadline:
            time.sleep(0.4)
            n = self.ev("document.querySelectorAll('[role=\"menuitem\"]').length", timeout=5000)
            if n:
                opened = True
                break
        if not opened:
            raise CDPError("模型菜单没有展开，客户端界面可能改版了")

        # 按名字点中对应项
        ok = self._click_rect(
            "(() => {"
            f"const want = {json.dumps(name)};"
            "const rows = [...document.querySelectorAll('[role=\"menuitem\"]')]"
            "  .filter(e => e.offsetParent !== null);"
            "const hit = rows.find(e => (e.innerText || '').replace(/\\s+/g, ' ').trim().startsWith(want));"
            "if (!hit) return '';"
            "const r = hit.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});"
            "})()")
        if not ok:
            self._call("Input.dispatchKeyEvent", {
                "type": "keyDown", "windowsVirtualKeyCode": 27,
                "key": "Escape", "code": "Escape"}, timeout=6000)
            raise CDPError(f"模型列表里没有「{name}」。可先用 doubao_status 看当前模型，"
                           f"或手动点一次模型按钮确认可选列表")

        time.sleep(0.8)
        after = self.current_model()
        if not after.startswith(name):
            raise CDPError(f"选模型没生效：期望「{name}」，chip 仍显示「{after}」")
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
    }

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
            }, timeout=6000)
            time.sleep(0.15)
        return pos.get("t", "")

    def current_env(self) -> str:
        if not self.ws:
            self.connect()
        return (self.ev(f"(() => {{const e = document.querySelector('{self._ENV_CHIP}');"
                        "return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim() : '';})()",
                        timeout=6000) or "")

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
                "button": "left", "clickCount": 1}, timeout=6000)
            time.sleep(0.15)

        deadline = time.time() + max(4, timeout)
        hit = ""
        while time.time() < deadline and not hit:
            time.sleep(0.4)
            hit = self._click_item(want, "menuitem")
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6000)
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
        before = self.current_env()
        if before == want:
            return {"env": before, "changed": False}

        self._trusted_click(self._ENV_CHIP)
        deadline = time.time() + 15
        hit = ""
        while time.time() < deadline and not hit:
            time.sleep(0.5)
            # 这项的菜单是「对话 / 工作任务 本地电脑 / 云电脑 / 设备名」，
            # 所以用包含匹配，不能整串相等
            hit = self._click_item(want, "menuitem", contains=True)
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6000)
            raise CDPError(f"执行环境菜单里没有「{want}」")

        deadline = time.time() + timeout
        after = self.current_env()
        while time.time() < deadline and after != want:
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
                "button": "left", "clickCount": 1}, timeout=6000)
            time.sleep(0.15)

        deadline = time.time() + max(4, timeout)
        hit = ""
        while time.time() < deadline and not hit:
            time.sleep(0.4)
            hit = self._click_item(want, "option")
        if not hit:
            for t in ("keyDown", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=6000)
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
            deadline = time.time() + max(5, wait)
            while time.time() < deadline:
                time.sleep(0.6)
                try:
                    href = self.ev("location.href", timeout=5000) or ""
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
        return {"mode": mode, "url": self.ev("location.href", timeout=6000)}

    # ---------- 附件上传 ----------

    def attach_files(self, paths, wait: int = 20) -> dict:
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

        doc = self._call("DOM.getDocument", {"depth": 0}, timeout=15000)
        root = ((doc.get("result") or {}).get("root") or {}).get("nodeId")
        if not root:
            raise CDPError("拿不到 DOM 根节点，客户端可能还没加载完")
        node = self._call("DOM.querySelector", {
            "nodeId": root,
            "selector": '[data-testid="upload-file-input"]',
        }, timeout=15000)
        node_id = (node.get("result") or {}).get("nodeId")
        if not node_id:
            raise CDPError("找不到上传用的 file input（[data-testid=upload-file-input]），"
                           "客户端界面可能改版了")
        self._call("DOM.setFileInputFiles", {"files": paths, "nodeId": node_id},
                   timeout=30000)

        # 等界面真的把附件挂上去：input 的 files 变了不代表上传完成。
        # 判据是输入区文本里出现了每个文件名，数元素个数会被重复节点骗。
        deadline = time.time() + max(5, wait)
        pending = {os.path.basename(p) for p in paths}
        while time.time() < deadline:
            time.sleep(0.8)
            try:
                shown = self.ev(
                    "(() => {const el = document.querySelector('[data-testid=\"chat_input\"]')"
                    " || document.body; return (el.innerText || '');})()", timeout=5000) or ""
            except CDPError:
                continue
            pending = {n for n in pending if n not in shown}
            if not pending:
                break
        if pending:
            raise CDPError(f"附件没挂上：{', '.join(sorted(pending))}。"
                           f"可能格式不在客户端 accept 列表里，或上传被拒")
        return {"attached": paths, "count": len(paths)}

    # ---------- 产物文件 ----------

    _ART_EXT = (".md", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
                ".pdf", ".csv", ".txt", ".html", ".png", ".jpg", ".jpeg",
                ".svg", ".json", ".zip")

    # 右侧面板里的文件名/路径藏在属性里，实测是绝对路径：
    #   data-file-name="C:/Users/xx/Doubao/chats/2026-11-25/new-chat-1/xxx.md"
    _ART_JS = r"""
    (() => {
      const attrs = ['data-file-name', 'download', 'title', 'data-path'];
      const found = Object.create(null);
      const root = document.querySelector('[data-testid="right-panel-container"]')
                || document.querySelector('[data-testid="samantha_layout_right_side"]')
                || document.body;
      root.querySelectorAll('*').forEach(e => {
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
        raw = self.ev(self._OPTIONS_JS, timeout=8000)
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
        if want.isdigit():
            hit = next((c for c in data["choices"] if c["index"] == int(want)), None)
            if hit:
                return hit
        return next((c for c in data["choices"]
                     if c["title"].startswith(want) or want in c["title"]), None)

    def _click_label(self, index: int) -> bool:
        pos = self.ev(
            "(() => {"
            "const fs = document.querySelector('[class*=\"interaction-options\"]');"
            "const ls = [...fs.querySelectorAll('label')];"
            f"const l = ls[{index - 1}];"
            "if (!l) return '';"
            "const r = l.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});"
            "})()", timeout=6000)
        if not pos:
            return False
        p = json.loads(pos)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": p["x"], "y": p["y"],
                "button": "left", "clickCount": 1}, timeout=6000)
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
                "button": "left", "clickCount": 1}, timeout=6000)
            time.sleep(0.2)
        return p.get("k", "")

    def pick_choice(self, choice) -> dict:
        """选选项，返回 {picked, mode}。

        面板有两种：
          - 单选（radio）：点 label 立刻发出去，没有确认按钮
          - 多选（checkbox，可能是「第 3/4 题」这种问卷）：勾完再点「下一个」或提交
        choice 支持序号/标题前缀，多选用逗号分隔（"1,3"）。
        """
        data = self.choices()
        if not data:
            raise CDPError("当前页面没有选项面板（可能已经选过或还没弹出来）")
        wants = [x.strip() for x in str(choice).replace("，", ",").split(",") if x.strip()]
        if not wants:
            raise CDPError("choice 不能为空")

        hits, missing = [], []
        for w in wants:
            h = self._match_choice(data, w)
            (hits.append(h) if h else missing.append(w))
        if missing:
            # 一个都对不上且只给了一项 → 当成自定义描述
            if len(wants) == 1 and not data.get("multi"):
                text = self._choose_custom(wants[0])
                return {"picked": text, "mode": "custom"}
            titles = "、".join(f'{c["index"]}{c["title"]}' for c in data["choices"])
            raise CDPError(f"没有「{'、'.join(missing)}」。可选：{titles}")
        if not data.get("multi") and len(hits) > 1:
            raise CDPError("这是单选面板，只能选一个")

        before_key = (data.get("question", ""),
                      tuple(c["title"] for c in data["choices"]))
        for h in hits:
            if not self._click_label(h["index"]):
                raise CDPError(f"点不到选项 {h['index']}{h['title']}")

        picked = "、".join(h["title"] for h in hits)
        if not data.get("multi"):
            # 单选：点完就发走了，等面板变化即可
            pass
        else:
            # 多选：勾完要点「下一个」/「提交」
            nav = self._click_nav(["下一个", "提交", "完成", "确定", "发送"])
            if not nav:
                raise CDPError(
                    "多选面板里没找到「下一个/提交」按钮，先把选项勾上了，"
                    "但发不出去。把这一刻的界面发我，我补按钮选择器")

        deadline = time.time() + 12
        while time.time() < deadline:
            time.sleep(0.5)
            now = self.choices()
            if not now:
                return {"picked": picked, "mode": "multi" if data.get("multi") else "single"}
            key = (now.get("question", ""),
                   tuple(c["title"] for c in now.get("choices") or []))
            if key != before_key:
                return {"picked": picked, "mode": "multi" if data.get("multi") else "single"}
        raise CDPError("点了选项但面板没动，可能没点中")

    def _choose_custom(self, text: str) -> str:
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
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": p["x"], "y": p["y"],
                "button": "left", "clickCount": 1}, timeout=6000)
            time.sleep(0.15)
        time.sleep(0.4)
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
        clicked = self._click_nav(["发送", "提交", "确定", "继续"])
        if not clicked:
            for t in ("keyDown", "char", "keyUp"):
                self._call("Input.dispatchKeyEvent", {
                    "type": t, "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13, "key": "Enter",
                    "code": "Enter", "text": "\r", "unmodifiedText": "\r"},
                    timeout=6000)
                time.sleep(0.12)
        time.sleep(1.0)
        if self.choices():
            raise CDPError("自定义描述填了，但面板还在，可能没提交成功")
        return text

    def answer_choices(self, answers, timeout: int = 300, on_progress=None) -> dict:
        """按顺序把整套问卷答完。

        answers 每项对应一次面板（多选写 "1,3"）。答完自动等结果；
        答案不够时把当前这题交回去，不瞎填。
        """
        pending = [str(a) for a in (answers or [])]
        picked = []
        start = time.time()
        while time.time() - start < timeout:
            panel = self.choices()
            if panel:
                if not pending:
                    raise NeedsChoice(
                        "答案不够，还有题没答", question=panel.get("question", ""),
                        choices=panel["choices"], multi=panel.get("multi", False),
                        step=panel.get("step", ""))
                picked.append(self.pick_choice(pending.pop(0)))
                continue
            try:
                res = self._wait_reply(
                    timeout=max(10, int(timeout - (time.time() - start))),
                    on_progress=on_progress)
            except NeedsChoice:
                if pending:
                    continue
                raise
            return {"picked": picked, "answer": res["answer"],
                    "artifacts": res["artifacts"]}
        raise StillRunning("问卷还没答完就超时了",
                           progress=self.task_state(),
                           conversation_id=(self.current_conversation() or {}).get(
                               "conversation_id", ""))

    def _wait_reply(self, timeout: int = 300, cancel_check=None,
                    start: float = None, on_progress=None) -> dict:
        """等一轮输出结束，返回 {answer, artifacts}。给「选完选项之后」用。"""
        if not self.ws:
            self.connect()
        start = start or time.time()
        baseline = self._snapshot_chats()
        quiet, state, text = 0, {}, ""
        while time.time() - start < timeout:
            time.sleep(2)
            if cancel_check and cancel_check():
                try:
                    self.last_stop = self.stop_generation()
                except Exception as e:
                    self.last_stop = {"stopped": False, "error": str(e)}
                raise CancelledError("请求被调用方取消")
            # 又弹出一个面板（多轮澄清）就停在这儿，交回去让调用方再选
            again = self.choices()
            if again and again["choices"]:
                raise NeedsChoice("又弹出了新的选项面板",
                                  question=again.get("question", ""),
                                  choices=again["choices"],
                                  multi=again.get("multi", False),
                                  step=again.get("step", ""))
            # 界面上弹了确认框/提示框，没人点掉任务就永远卡着——别干等到超时
            dlg = self.blocking_dialog()
            if dlg:
                try:
                    cid = self.current_conversation().get("conversation_id") or ""
                except Exception:
                    cid = ""
                raise BlockedDialog(
                    "界面上有弹窗挡着：%s" % (dlg.get("text") or "")[:80],
                    dialog=dlg, conversation_id=cid)
            state = self.task_state()
            quiet = 0 if state.get("working") else quiet + 1
            if on_progress:
                try:
                    on_progress(state)
                except Exception:
                    pass
            nodes = self._nodes()
            if len(nodes) >= 2:
                text = self._extract_reply(
                    max(nodes, key=lambda n: n["i"])["t"], "")
            if quiet >= 3 and text:
                break
            if quiet >= 4 and not text:
                arts = self.collect_artifacts(since_ts=start, baseline=baseline)
                if arts:
                    break
        arts = self.collect_artifacts(since_ts=start, baseline=baseline)
        self.last_artifacts = arts
        return {"answer": text, "artifacts": arts, "progress": state}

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
            st = json.loads(raw) if raw else {}
        except Exception:
            st = {}
        # 计时器是最可靠的判据；有些版本在「继续处理任务中」阶段不显示计时器，
        # 但停止按钮还在，这时也算在跑，否则会误判成干完了。
        st["working"] = bool(st.get("timer")) or (
            bool(st.get("phase")) and bool(st.get("break_visible")))
        st.setdefault("timer", "")
        st.setdefault("phase", "")
        st.setdefault("seconds", None)
        st.setdefault("break_visible", False)
        return st

    def collect_artifacts(self, since_ts: float = 0, limit: int = 20,
                          baseline: dict = None) -> list:
        """收集本轮任务产出的文件。

        两条来源：
          1) 右侧面板/文档区元素属性里的绝对路径
          2) 兜底扫 %USERPROFILE%\\Doubao\\chats\\<今天>\\ 下写过的文件
              （工作模式确实把产物写在这里，实测 2026-11-25/new-chat-1 下有多个 .md）

        只认白名单后缀 + 必须真实存在 + 修改时间晚于本次任务开始，
        并且要排除 baseline 里已存在的文件（baseline 是任务开始时的快照，
        不加这个会把别的会话今天写的文件算进来）。
        """
        paths = []
        try:
            raw = self.ev(self._ART_JS, timeout=10000)
            paths = json.loads(raw) if raw else []
        except Exception:
            paths = []

        root = self._chats_root()
        if os.path.isdir(root):
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    paths.append(os.path.join(dirpath, fn))

        out, seen = [], set()
        for p in paths:
            p = str(p).replace("\\", "/")
            if not p.lower().endswith(self._ART_EXT):
                continue
            if p in seen:
                continue
            local = p.replace("/", os.sep)
            if not os.path.exists(local):
                continue
            try:
                mt = os.path.getmtime(local)
                size = os.path.getsize(local)
            except OSError:
                continue
            if since_ts and mt < since_ts - 120:
                continue
            if baseline is not None:
                old = baseline.get(os.path.normcase(local))
                # 任务开始前就有、而且没被改过 → 不是这轮的产物
                if old is not None and abs(old - mt) < 1e-6:
                    continue
            seen.add(p)
            out.append({
                "path": local,
                "name": os.path.basename(local),
                "size": size,
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt)),
            })
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return out[:limit]

    def _wait_not_working(self, sec: int = 6) -> bool:
        """等界面不再显示「已处理 X 分」且停止按钮消失——用来验证停止到底成没成"""
        deadline = time.time() + sec
        calm = 0
        while time.time() < deadline:
            time.sleep(0.8)
            st = self.task_state()
            busy = st.get("working") or st.get("break_visible")
            calm = 0 if busy else calm + 1
            if calm >= 2:
                return True
        return False

    _CHIP_TIDS = ("chat_input_action_model", "chat_input_action_mode",
                  "upload_file_button", "chat_input_send_button",
                  "chat_input_question_close_button")

    def _composer_right_button(self) -> dict:
        """找输入框那一栏里的「停止」控件。

        实测：生成时右端那个圆钮是 **div，不是 button**，所以按 button 找永远找不到；
        它在部分版本里有 testid `chat_input_local_break_button`（没有 aria-label）。
        先按 testid 精确命中；命中不了再按位置兜底（模型胶囊右边、非胶囊类的可见控件），
        避免误点左边的「更多」菜单。
        """
        blacklist = json.dumps(list(self._CHIP_TIDS))
        pos = self.ev("""(() => {
          const bad = %s;
          const pack = (e, kind) => {
            const r = e.getBoundingClientRect();
            return JSON.stringify({
              x: Math.round(r.x + r.width / 2),
              y: Math.round(r.y + r.height / 2),
              tid: e.getAttribute('data-testid') || '',
              aria: e.getAttribute('aria-label') || '',
              kind: kind});
          };
          const brk = [...document.querySelectorAll('[data-testid*="break_button"]')]
            .find(e => e.offsetParent !== null
                    && e.getBoundingClientRect().width > 16);
          if (brk) return pack(brk, 'break');

          const inp = document.querySelector('[data-testid="chat_input_input"]');
          if (!inp) return '';
          let box = inp;
          for (let i = 0; i < 10 && box.parentElement; i++) {
            box = box.parentElement;
            if (box.querySelector('[data-testid="chat_input_send_button"]')) break;
          }
          const chip = box.querySelector('[data-testid="chat_input_action_model"]');
          const edge = chip ? chip.getBoundingClientRect().right : 0;
          const cands = [...box.querySelectorAll('button, [role="button"], [class*="cursor-pointer"]')]
            .filter(b => {
              const r = b.getBoundingClientRect();
              if (r.width < 20 || r.height < 20 || b.offsetParent === null) return false;
              if (r.x < edge - 8) return false;
              const tid = b.getAttribute('data-testid') || '';
              if (bad.indexOf(tid) >= 0) return false;
              return true;
            }).sort((a, b) => b.getBoundingClientRect().x - a.getBoundingClientRect().x);
          if (!cands.length) return '';
          return pack(cands[0], 'pos');
        })()""" % blacklist, timeout=6000)
        if not pos:
            return {}
        try:
            return json.loads(pos)
        except Exception:
            return {}

    def _click_at(self, x: int, y: int) -> None:
        """在页面上发一次真鼠标点击（React 只认这种，JS 的 click() 常常不灵）"""
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._call("Input.dispatchMouseEvent", {
                "type": t, "x": x, "y": y,
                "button": "left", "clickCount": 1}, timeout=6000)
            time.sleep(0.15)

    def stop_generation(self) -> dict:
        """尽力停掉当前正在跑的任务。

        踩过的坑：
          - 生成时右端那个停止钮是 div 不是 button，按 button 找永远找不到；
            它有 testid `chat_input_local_break_button`，没有 aria-label。
          - 界面上任何含「停止」的文本节点都可能命中历史消息，不能盲点，
            只认真能点的元素（button / role=button / cursor-pointer）。
          - 「继续处理任务中」阶段可能只有停止钮、没有计时器，
            所以判「还在跑」要两个信号一起看。
        顺序：精确 testid → 可点的「停止」类元素 → 位置兜底 → Esc。
        每步点完都要等界面真的静下来才算成功。
        """
        if not self.ws:
            self.connect()

        btn = self._composer_right_button()
        if btn.get("kind") == "break":
            self._click_at(btn["x"], btn["y"])
            if self._wait_not_working(8):
                return {"stopped": True, "method": "break-button", "button": btn}
            return {"stopped": False, "method": "break-button", "button": btn,
                    "note": "点了停止按钮，但界面还在跑"}

        clicked = self._click_rect(
            "(() => {"
            "const hit = [...document.querySelectorAll("
            "  'button, [role=\"button\"], [class*=\"cursor-pointer\"]')].find(e => {"
            "  if (e.offsetParent === null) return false;"
            "  const a = e.getAttribute('aria-label') || '';"
            "  const t = (e.innerText || '').trim();"
            "  if (!/停止|中断|终止/.test(a) && !(t && t.length < 8 && /停止|中断|终止/.test(t))) return false;"
            "  const r = e.getBoundingClientRect();"
            "  return r.width > 0 && r.height > 0;"
            "});"
            "if (!hit) return '';"
            "const r = hit.getBoundingClientRect();"
            "return JSON.stringify({x: Math.round(r.x + r.width / 2),"
            " y: Math.round(r.y + r.height / 2)});"
            "})()")
        if clicked:
            if self._wait_not_working(5):
                return {"stopped": True, "method": "click"}
            return {"stopped": False, "method": "click",
                    "note": "点到了「停止」类按钮，但界面还在跑"}

        if btn:
            self._click_at(btn["x"], btn["y"])
            if self._wait_not_working(6):
                return {"stopped": True, "method": "click-right", "button": btn}

        for t in ("keyDown", "keyUp"):
            self._call("Input.dispatchKeyEvent", {
                "type": t, "windowsVirtualKeyCode": 27,
                "key": "Escape", "code": "Escape"}, timeout=6000)
        return {"stopped": self._wait_not_working(4), "method": "escape",
                "note": "没认出停止按钮，已发 Esc；是否真的停下以界面为准"}

    def _finish_answer(self, text: str, question: str, start: float) -> str:
        """剥元信息 + 顺手把产物收集好，放在 self.last_artifacts"""
        ans = self._extract_reply(text, question)
        try:
            self.last_artifacts = self.collect_artifacts(
                since_ts=start, baseline=self._art_baseline)
        except Exception:
            self.last_artifacts = []
        return ans

    def wait_for_answer(self, conversation_id: str = None, timeout: int = 600,
                        poll: int = 2, on_progress=None) -> dict:
        """等会话里正在跑的任务结束，返回结果（不发送任何新消息）。

        工作模式跑长任务时聊天区可能一直没有正文，所以完成判据是
        「步骤标签停了 + 有输出」：连续 3 轮不在跑，且出现了新产物或新正文。
        """
        if not self.ws:
            self.connect()
        if conversation_id:
            self.open_conversation(conversation_id)
        try:
            conv = self.current_conversation()
        except Exception:
            conv = {}
        baseline = self._snapshot_chats()
        start = time.time()
        quiet = 0
        state = {}

        def latest_answer() -> str:
            # 只有一个节点说明回复还没出（那一个是提问气泡），别把问题当答案
            nodes = self._nodes()
            if len(nodes) < 2:
                return ""
            return self._extract_reply(max(nodes, key=lambda n: n["i"])["t"], "")

        while time.time() - start < timeout:
            time.sleep(poll)
            # 任务在反问（选项面板）或界面被弹窗挡住：干等下去也不会有结果，
            # 提前把状态交回去，别拖到超时
            panel = self.choices()
            if panel and panel.get("choices"):
                raise NeedsChoice(
                    "工作模式弹出了选项面板，需要先选一个才继续",
                    question=panel.get("question", ""),
                    choices=panel["choices"],
                    conversation_id=conv.get("conversation_id") or "",
                    multi=panel.get("multi", False),
                    step=panel.get("step", ""))
            dlg = self.blocking_dialog()
            if dlg:
                raise BlockedDialog(
                    "界面上有弹窗挡着：%s" % (dlg.get("text") or "")[:80],
                    dialog=dlg,
                    conversation_id=conv.get("conversation_id") or "")
            state = self.task_state()
            quiet = 0 if state.get("working") else quiet + 1
            if on_progress:
                try:
                    on_progress(state)
                except Exception:
                    pass
            text = latest_answer()
            if quiet >= 3 and text:
                arts = self.collect_artifacts(since_ts=start, baseline=baseline)
                return {
                    "status": "done",
                    "answer": self._extract_reply(text, ""),
                    "artifacts": arts,
                    "progress": state,
                    "conversation_id": conv.get("conversation_id"),
                    "conversation_title": conv.get("title"),
                    "waited": round(time.time() - start, 1),
                }
            if quiet >= 4 and not text:
                arts = self.collect_artifacts(since_ts=start, baseline=baseline)
                if arts:
                    return {
                        "status": "done",
                        "answer": "",
                        "artifacts": arts,
                        "progress": state,
                        "conversation_id": conv.get("conversation_id"),
                        "conversation_title": conv.get("title"),
                        "waited": round(time.time() - start, 1),
                    }
        arts = self.collect_artifacts(since_ts=start, baseline=baseline)
        return {
            "status": "running",
            "answer": "",
            "artifacts": arts,
            "progress": state,
            "conversation_id": conv.get("conversation_id"),
            "conversation_title": conv.get("title"),
            "waited": round(time.time() - start, 1),
        }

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
        """等输入框就绪 → 清空 → 聚焦塞字（没落地就重塞）→ 派发 input → 回车。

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

        # 上一次失败可能把字留在框里，不先清会和这次拼在一起
        self._clear_input()

        got = 0
        for _ in range(3):
            self._focus_input()
            time.sleep(0.4)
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
        self._focus_input()
        time.sleep(0.2)

        for t in ("keyDown", "char", "keyUp"):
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

        # 回车没发出去就点发送按钮兜底（有文字时它是可见且可用的）
        time.sleep(0.8)
        left = self.ev(f"""(() => {{
          const el = {self._INPUT_SEL};
          return el ? (el.innerText || '').trim().length : 0;
        }})()""")
        if left:
            pos = self.ev("""(() => {
              const b = document.querySelector('[data-testid="chat_input_send_button"]');
              if (!b || b.offsetParent === null) return '';
              const r = b.getBoundingClientRect();
              return JSON.stringify({
                x: Math.round(r.x + r.width / 2),
                y: Math.round(r.y + r.height / 2)});
            })()""", timeout=6000)
            if pos:
                p = json.loads(pos)
                for t in ("mouseMoved", "mousePressed", "mouseReleased"):
                    self._call("Input.dispatchMouseEvent", {
                        "type": t, "x": p["x"], "y": p["y"],
                        "button": "left", "clickCount": 1}, timeout=6000)
                    time.sleep(0.15)
                time.sleep(0.6)

    def _clear_input(self) -> None:
        """把输入框清空（重发前用）：先全选再退格"""
        self.ev(f"""(() => {{
          const el = {self._INPUT_SEL};
          if (!el) return 'no-el';
          el.focus();
          const sel = window.getSelection();
          const r = document.createRange();
          r.selectNodeContents(el);
          sel.removeAllRanges(); sel.addRange(r);
          return 'ok';
        }})()""")
        time.sleep(0.3)
        for t in ("keyDown", "keyUp"):
            self._call("Input.dispatchKeyEvent", {
                "type": t, "windowsVirtualKeyCode": 8,
                "key": "Backspace", "code": "Backspace"}, timeout=6000)
            time.sleep(0.1)
        time.sleep(0.5)

    def ask(self, question: str, timeout: int = 300,
            wait_settle: int = 6, conversation_id: str = None,
            cancel_check=None, mode: str = None,
            model: str = None, files=None,
            env: str = None, permission: str = None, project: str = None,
            on_progress=None) -> str:
        """
        发一条消息并等待回复

        question: 要问的内容
        timeout:  最长等待秒数（豆包处理长任务可能要好几分钟）
        wait_settle: 捕获到响应后再等几秒，让流式输出结束
        conversation_id: 指定会话 ID；给了就先切过去再发，
                         不传则在当前会话里发（新会话由豆包自己创建）
        cancel_check: 可选的无参回调，返回 True 表示调用方已取消。
                      只在等待回复的轮询里检查（每轮 2 秒一次），
                      不会中断已经开始的那次发送。
        mode: 新建时用哪种模式，"work"（办公任务，默认）或 "chat"（对话）。
              给了 conversation_id 就忽略它——既有会话的类型是自带的。
        model: 可选，模型名（如「豆包 2.1 Pro」「DeepSeek V4.1 Flash」「自动」）。
               给了就在发送前点开模型菜单选一次，选不中直接报错，不猜。
        files: 可选，本地文件路径列表，先作为附件塞进输入框再提问
               （图片/PDF/Word/Excel/代码等，格式以客户端的 accept 列表为准）
        env: 可选，执行环境 "local" / "cloud"，或设备名。只在新建页有效。
        permission: 可选，权限档位 "ask" / "auto" / "all"。只在新建页有效。
        project: 可选，把这条任务归到哪个项目下。只在新建页有效。
        """
        if not self.ws:
            self.connect()

        # 指定会话：先切过去，再走原来的发送流程
        if conversation_id:
            self.open_conversation(conversation_id)
        elif mode:
            self.ensure_new_page(mode)

        # 这几项都是新建页上的胶囊，顺序有讲究：项目会改工作目录，
        # 环境可能换一台机器，权限跟着环境走，模型最后按当前环境再挑。
        if project and not conversation_id:
            self.last_project = self.set_project(project)
        if env and not conversation_id:
            self.last_env = self.set_env(env)
        if permission and not conversation_id:
            self.last_permission = self.set_permission(permission)

        if model:
            self.select_model(model)

        if files:
            self.last_attachments = self.attach_files(files)

        if cancel_check and cancel_check():
            raise CancelledError("请求在发送前被取消")

        self.last_artifacts = []
        # 产物判定的基线：此刻目录里已有的文件都不算这轮的产出
        try:
            self._art_baseline = self._snapshot_chats()
        except Exception:
            self._art_baseline = {}

        # 1. 不做基线快照了：整段历史在路由切换/重渲染时会被重建，
        #    data-* 标记和文本快照都会失效（实测切会话时正是这样把旧回答当成了新回答）。
        #    改为在下面以「本轮提问气泡出现」为锚点，只取它之后的节点。

        # 2. 确认输入框存在
        # 优先锚定 chat_input_input：工作模式页面上还有文档编辑器，
        # 全页的 contenteditable 能到几百个，直接取第一个可能抓到隐藏编辑器。
        has_box = self.ev(f"!!({self._INPUT_SEL})")
        if not has_box:
            raise CDPError("找不到输入框，客户端界面可能未就绪或是登录页")

        # 3. 输入并回车
        self._compose_and_send(question)

        # 4. 确认这条真的发出去了：界面上要出现本轮提问气泡。
        #    没出现多半是焦点丢了（工作模式页上 contenteditable 很多），
        #    清空重发一次，比直接报错有用。
        seen_question = False
        for attempt in range(2):
            wait = 8 if attempt == 0 else 6
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(0.8)
                _, seen = self._pick_answer(self._nodes(), question)
                if seen:
                    seen_question = True
                    break
            if seen_question:
                break
            if attempt == 0:
                self._clear_input()
                self._compose_and_send(question)

        # 6. 轮询等回复
        #
        # 页面结构要点（2026-11-29 实测）：
        #   [data-testid*="message"] 会命中 message-list 等容器（见 _NODES_JS 注释），
        #   已改为锚定 message_text_content。
        #
        # 判定「本轮回答」的锚点：先找到本轮提问气泡（文本 == 问题），
        # 只取 DOM 顺序在它之后的节点。这样即使整段历史被重新渲染、
        # 标记全部丢失，也不会把上一条旧回答当成本轮结果。
        start = time.time()
        prev_sig = None
        stable_rounds = 0
        quiet_rounds = 0
        best_text = ""

        while time.time() - start < timeout:
            time.sleep(2)
            if cancel_check and cancel_check():
                # 取消不只是停止等待：顺手把界面上的生成也停掉，
                # 否则豆包会在后台继续写完，白烧额度
                try:
                    self.last_stop = self.stop_generation()
                except Exception as e:
                    self.last_stop = {"stopped": False, "error": str(e)}
                raise CancelledError("请求被调用方取消")
            text, seen = self._pick_answer(self._nodes(), question)
            seen_question = seen_question or seen
            # 它反问澄清时会弹一个选项面板，停在这儿等人选。
            # 这时候再怎么等都等不到正文，直接把选项交回去。
            panel = self.choices()
            if panel and panel.get("choices"):
                try:
                    cid = self.current_conversation().get("conversation_id") or ""
                except Exception:
                    cid = ""
                raise NeedsChoice(
                    "工作模式弹出了选项面板，需要先选一个才继续",
                    question=panel.get("question", ""),
                    choices=panel["choices"], conversation_id=cid,
                    multi=panel.get("multi", False), step=panel.get("step", ""))
            # 界面被模态弹窗挡住（登录失效、确认框之类）——没人点掉就永远等不到回复
            dlg = self.blocking_dialog()
            if dlg:
                try:
                    cid = self.current_conversation().get("conversation_id") or ""
                except Exception:
                    cid = ""
                raise BlockedDialog(
                    "界面上有弹窗挡着：%s" % (dlg.get("text") or "")[:80],
                    dialog=dlg, conversation_id=cid)
            # 工作模式跑长任务时，聊天区可以长时间一个字都没有，
            # 只在右边写文件、中间刷步骤标签。所以要单独看「还在跑吗」。
            state = self.task_state()
            quiet_rounds = 0 if state.get("working") else quiet_rounds + 1

            # 把现场进度交出去（服务端会转成 notifications/progress）
            if on_progress:
                try:
                    on_progress(state)
                except Exception:
                    pass

            if not text:
                # 没有正文但任务已经静下来、而且确实写了文件 → 这就是做完了
                if quiet_rounds >= 3:
                    arts = []
                    try:
                        arts = self.collect_artifacts(
                            since_ts=start, baseline=self._art_baseline)
                    except Exception:
                        arts = []
                    if arts:
                        self.last_artifacts = arts
                        return self._finish_answer("", question, start)
                continue

            if text == prev_sig:
                stable_rounds += 1
            else:
                stable_rounds = 0
                prev_sig = text
                best_text = text

            # 连续 3 轮不变（约 6 秒）→ 这轮输出停了。
            # 但如果任务还在跑（步骤标签还在刷），这多半只是中间小结，继续等。
            if stable_rounds >= 3:
                if state.get("working"):
                    stable_rounds = 0
                    continue
                time.sleep(wait_settle)
                final, _ = self._pick_answer(self._nodes(), question)
                return self._finish_answer(final or best_text, question, start)

        # 超时不等于失败：工作模式经常要跑好几分钟，
        # 把进度、已产出的文件和会话 ID 都带出去，调用方可以接着等
        arts = []
        try:
            arts = self.collect_artifacts(since_ts=start, baseline=self._art_baseline)
            self.last_artifacts = arts
        except Exception:
            arts = []
        try:
            state = self.task_state()
            conv = self.current_conversation()
            cid = conv.get("conversation_id") or ""
        except Exception:
            state, cid = {}, ""
        if not seen_question:
            raise CDPError(
                "发送后未在界面上找到本轮提问气泡，消息可能没有发出去"
                "（检查输入框焦点、登录态或界面是否被切换）")
        raise StillRunning(
            f"等待超时（{timeout} 秒），任务还在跑（{state.get('timer') or '无计时'}）。"
            f"用 conversation_id 接 doubao_wait 继续等，或调大 timeout",
            progress=state, artifacts=arts,
            conversation_id=cid, answer=best_text)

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
        start = time.time()
        self._compose_and_send(question)
        seen = False
        resent = False
        last_text = ""
        stable_since = None
        while time.time() - start < timeout:
            time.sleep(poll)
            if cancel_check and cancel_check():
                raise CancelledError("请求被调用方取消")
            text, seen_now = self._pick_answer(self._nodes(), question)
            seen = seen or seen_now
            if not seen and not resent and time.time() - start >= 12:
                # 和 ask() 同款兜底：发出去十几秒还看不到本轮提问气泡，补发一次
                resent = True
                try:
                    self._clear_input()
                except Exception:
                    pass
                self._compose_and_send(question)
                continue
            panel = self.choices()
            if panel and panel.get("choices"):
                try:
                    cid = self.current_conversation().get("conversation_id") or ""
                except Exception:
                    cid = ""
                raise NeedsChoice(
                    "工作模式弹出了选项面板，需要先选一个才继续",
                    question=panel.get("question", ""),
                    choices=panel["choices"], conversation_id=cid,
                    multi=panel.get("multi", False), step=panel.get("step", ""))
            dlg = self.blocking_dialog()
            if dlg:
                try:
                    cid = self.current_conversation().get("conversation_id") or ""
                except Exception:
                    cid = ""
                raise BlockedDialog(
                    "界面上有弹窗挡着：%s" % (dlg.get("text") or "")[:80],
                    dialog=dlg, conversation_id=cid)
            if seen and text and check(text):
                return {"ok": True, "text": text,
                        "seconds": round(time.time() - start, 1), "reason": ""}
            if text != last_text:
                last_text = text
                stable_since = time.time()
            elif text and stable_since is not None and \
                    time.time() - stable_since >= stable_seconds:
                return {"ok": False, "text": text,
                        "seconds": round(time.time() - start, 1), "reason": "stable"}
        return {"ok": False, "text": last_text,
                "seconds": round(time.time() - start, 1), "reason": "timeout"}

    _PICK_JS = """
    const pick = () => {
      const bad = ['message-list', 'message_action_bar'];
      const ok = el => bad.indexOf(el.getAttribute('data-testid') || '') < 0;
      let els = document.querySelectorAll('[data-testid="message_text_content"]');
      if (!els.length) els = document.querySelectorAll('[data-testid="message_content"]');
      if (!els.length) els = document.querySelectorAll('[data-testid*="message"]');
      return Array.from(els).filter(ok);
    };
    """

    # 注意：不能用 [data-testid*="message"] 一把抓——它同时命中
    # message-list（整个会话容器，实测 5000+ 字）、message_action_bar 等。
    # 优先锚定单条消息正文 message_text_content，缺失时才逐级退化。
    _NODES_JS = """
    (() => {
      __PICK__
      const arr = [];
      pick().forEach((el, i) => {
        const t = (el.innerText || '').trim();
        if (!t) return;
        arr.push({t: t, i: i, len: t.length});
      });
      return JSON.stringify(arr);
    })()
    """.replace("__PICK__", _PICK_JS)

    def _nodes(self) -> list:
        """读出当前所有消息节点的文本、位置、是否为本轮新增"""
        cur = self.ev(self._NODES_JS)
        try:
            return json.loads(cur) if cur else []
        except Exception:
            return []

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

        以「本轮提问气泡」为锚点，只取 DOM 顺序在它之后的节点。
        整段历史被重渲染、标记丢失时，也不会把旧回答当成本轮结果。
        """
        q = cls._norm(question)
        if not q:
            return "", False

        marks = [n for n in nodes if cls._norm(n["t"]) == q]
        if not marks:
            # 长问题在界面上可能带少量前缀/后缀，退化为「包含且长度接近」
            marks = [n for n in nodes
                     if len(q) >= 8 and q in cls._norm(n["t"])
                     and len(cls._norm(n["t"])) <= len(q) + 30]
        if not marks:
            return "", False

        qi = max(n["i"] for n in marks)
        # 不再要求长度 > 20：短回答（"收到"）同样是合法结果；
        # 元信息节点已经被 message_text_content 选择器排除。
        after = [n for n in nodes if n["i"] > qi]
        if not after:
            return "", True
        return max(after, key=lambda n: n["i"])["t"], True

    _META_EXACT = {"免费", "复制", "分享", "重新生成", "点赞", "踩"}

    @staticmethod
    def _extract_reply(full_text: str, question: str) -> str:
        """剥掉尾部元信息，留下正文。

        只从末尾往前剥（最多 6 行），不做全文过滤——
        否则正文里恰好以「今天」「昨天」开头的一行会被误删。
        """
        lines = [l.strip() for l in full_text.split("\n")]
        q = question.strip()

        # 去掉开头的元信息（外层容器的「共用时 5 分 7 秒」在头部）与重复提问
        head = 0
        while lines and head < 3:
            s = lines[0]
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
            s = lines[-1]
            if not s:
                lines.pop()
                continue
            if (s.startswith("共用时") or s.startswith("今天 ")
                    or s.startswith("昨天 ") or s in DoubaoCDP._META_EXACT):
                lines.pop()
                removed += 1
                continue
            break

        out = [l for l in lines if l]
        return "\n".join(out).strip() or full_text.strip()


# ---------- 便捷函数 ----------

def ask(question: str, timeout: int = 300) -> str:
    """一行调用"""
    with DoubaoCDP() as db:
        return db.ask(question, timeout=timeout)


def status() -> dict:
    return DoubaoCDP().status()


def launch_client(port: int = DEFAULT_CDP_PORT) -> bool:
    """启动客户端并带 CDP 端口"""
    try:
        subprocess.Popen(
            [CLIENT_EXE, f"--remote-debugging-port={port}"],
            creationflags=0x00000008,  # DETACHED_PROCESS
        )
        return True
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
