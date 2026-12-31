"""Normal Windows application shutdown: one previously verified process only."""
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
import os
import sys
import time

from . import desktop, instances, jobs, win_listener
from .cdp_client import CDPError, DoubaoCDP
from .config import background_desktop, port_number
from .runtime import database, window_lock


class _Unique(ct.Structure):
    _fields_ = [("pid", wt.DWORD), ("created", wt.FILETIME)]


class _App(ct.Structure):
    _fields_ = [("process", _Unique), ("app", wt.WCHAR * 256), ("service", wt.WCHAR * 64),
                ("kind", ct.c_int), ("status", wt.ULONG), ("session", wt.DWORD), ("restart", wt.BOOL)]


def _check(result):
    if result:
        raise OSError(result, "Windows 无法完成本次正常退出请求")


@contextmanager
def _single_client(identity):
    """Use a process reference only. No file, service or other app registrations."""
    if sys.platform != "win32":
        raise OSError("仅支持 Windows")
    pid, created = identity
    if not pid or not created:
        raise OSError("无效的客户端标识")
    rm = ct.WinDLL("rstrtmgr", use_last_error=True)
    d, p = wt.DWORD, ct.c_void_p
    rm.RmStartSession.argtypes = [ct.POINTER(d), d, wt.LPWSTR]
    rm.RmRegisterResources.argtypes = [d, wt.UINT, p, wt.UINT, ct.POINTER(_Unique), wt.UINT, p]
    rm.RmGetList.argtypes = [d, ct.POINTER(wt.UINT), ct.POINTER(wt.UINT), ct.POINTER(_App), ct.POINTER(d)]
    rm.RmShutdown.argtypes = [d, wt.ULONG, p]
    rm.RmEndSession.argtypes = [d]
    session, key = d(), ct.create_unicode_buffer(33)
    process = _Unique(pid, wt.FILETIME(created & 0xffffffff, created >> 32))
    _check(rm.RmStartSession(ct.byref(session), 0, key))
    try:
        _check(rm.RmRegisterResources(session, 0, None, 1, ct.byref(process), 0, None))
        app, needed, count, reason = _App(), wt.UINT(), wt.UINT(1), d()
        _check(rm.RmGetList(session, ct.byref(needed), ct.byref(count), ct.byref(app), ct.byref(reason)))
        target = app.process
        if (reason.value or count.value != 1 or target.pid != pid or app.service or
                (target.created.dwHighDateTime << 32) | target.created.dwLowDateTime != created or
                app.kind not in (1, 2)):
            raise OSError("无法确认仅有目标 GUI 进程受影响，未尝试退出")
        # Flags = 0 explicitly disallows forced termination. Never confirm any prompt.
        yield lambda: _check(rm.RmShutdown(session, 0, None))
    finally:
        rm.RmEndSession(session)


@contextmanager
def _mode(port, background):
    # Local CLI only, before any stdio workers are created. Restore even on Ctrl+C.
    settings = {"DOUBAO_CDP_PORT": str(port), "DOUBAO_ISOLATED": "1",
                "DOUBAO_DESKTOP": "background" if background else "interactive"}
    old = {k: os.environ.get(k) for k in settings}
    try:
        os.environ.update(settings)
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ExitBlocked(CDPError):
    """A known preflight refusal. Only the fixed reason may enter timer reports."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _idle(db, login):
    """No navigating, closing dialogs or interacting with account controls."""
    pages = db._local_json("/json", 3)
    allowed = ("doubao://doubao-chat/", "doubao://doubao-launcher/", "doubao://doubao-background/")
    active = [p.get("url", "") for p in pages if p.get("type") == "page"]
    if (sum(url.startswith(allowed[0]) for url in active) != 1
            or any(not (url + "/").startswith(allowed) for url in active)):
        raise ExitBlocked("page", "专用实例打开了其他页面或无法识别窗口，未退出")
    if db.blocking_dialog():
        raise ExitBlocked("dialog", "专用客户端有待确认的弹窗，未退出")
    if db.choices():
        raise ExitBlocked("choices", "专用客户端有待选择的选项，未退出")
    if db.task_state().get("working"):
        raise ExitBlocked("generating", "专用客户端正在处理任务，未退出")
    if login and db.current_conversation().get("conversation_id"):
        raise CDPError("登录窗口已打开会话，请检查任务后再运行 --login")
    # An empty, logged-out instance can also need closing for the first login.
    check = db.ev(r"""((login) => {
      if (document.readyState !== 'complete' || !['doubao:', 'chrome:'].includes(location.protocol) ||
          location.host !== 'doubao-chat' || (login && location.pathname.replace(/\/$/, '') !== '/chat'))
        return 'page';
      if ([...document.querySelectorAll('[data-testid*="break_button"]')].some(e => e.offsetWidth > 16))
        return 'generating';
      const box = document.querySelector('[data-testid=chat_input_input]');
      const el = box?.querySelector('[contenteditable=true]') || box;
      if (!el) return 'page';
      if (el.textContent.trim()) return 'draft';
      if (__ATTACHED__) return 'attachment';
      const item = el.querySelector('.node-mention,img:not(.ProseMirror-separator),video,[data-attachment-id]');
      if (item) return item.matches('.node-mention') ? 'draft' : 'attachment';
      if ([...document.querySelectorAll('input[type=file]')].some(e => e.files?.length))
        return 'attachment';
      if ([...document.querySelectorAll('[aria-modal=true],[role=dialog]')].some(e => e.offsetWidth))
        return 'dialog';
      return true;
    })(__LOGIN_WINDOW__)""".replace("__ATTACHED__", DoubaoCDP._ATTACHED_JS)
       .replace("__LOGIN_WINDOW__", "true" if login else "false"), read_only=True)
    if check is not True:
        reason = check if check in ("page", "generating", "draft", "attachment", "dialog") else "check_failed"
        raise ExitBlocked(reason, "有草稿、附件、弹窗或页面未就绪，未退出")


class OwnerChanged(CDPError):
    """The listener changed before a shutdown request was sent."""


def _close(port, identity, login=False, *, before_request=None):
    background = background_desktop()
    if login == background or not identity or port == 9222:
        raise CDPError("仅允许管理已核验的后台客户端或它的专用登录窗口")
    if jobs.has_unfinished():
        raise ExitBlocked("pending_tasks", "有未收取或待确认的任务，请先用 doubao_tasks 和 doubao_wait 核对")

    def shutdown():
        if instances.verified_identity(port) != identity:
            raise OwnerChanged("目标进程已变化，未退出")
        with _single_client(identity) as request:
            with DoubaoCDP(port=port) as db:
                _idle(db, login)
            desktop.ensure_single_window(port, identity[0], background)
            if instances.verified_identity(port) != identity:
                raise OwnerChanged("退出前客户端已变化，未退出")
            if before_request is not None:
                before_request()
            request()

    with win_listener.watch_exit(identity) as exited:
        if background:
            desktop.on_desktop(port, shutdown)
        else:
            shutdown()
        if not exited(15000) or win_listener.identity(port) is not None:
            raise CDPError("客户端未确认退出，请检查是否有未保存提示，未强制结束")


def _logged_in(port):
    # Only booleans leave the client. Do not inspect passwords, QR codes or account data.
    with DoubaoCDP(port=port) as db:
        return db.ev("""(() => {
          const visible = s => !!document.querySelector(s)?.offsetWidth;
          return document.readyState === 'complete' && !(__LOGIN__)
            && (visible('[data-testid=sidebar_footer_setting_entry]')
                || visible('[data-testid=chat_header_avatar_button]'))
            && visible('[data-testid=chat_input_input]')
            && !visible('[data-testid=to_login_button]');
        })()""".replace("__LOGIN__", DoubaoCDP._LOGIN_JS), read_only=True) is True


def _login_reference(port, identity=None):
    """Persist only PID and creation time for an interrupted local sign-in."""
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS signins (port INTEGER PRIMARY KEY, "
                   "pid INTEGER, created INTEGER)")
        if identity is not None:
            db.execute("INSERT OR REPLACE INTO signins VALUES (?,?,?)", (port, *identity))
            return identity
        row = db.execute("SELECT pid,created FROM signins WHERE port=?", (port,)).fetchone()
        return tuple(row) if row else None


def _login(port, resume=None):
    """Only close a client started by this command or an interrupted run of it."""
    with _mode(port, False):
        current = win_listener.identity(port)
        if resume is not None:
            if current != resume or _login_reference(port) != resume:
                raise CDPError("端口正由其他前台实例使用，未接管。请先正常退出该实例")
            identity = instances.verified_identity(port)
            if identity != resume:
                raise CDPError("登录窗口已变化，未退出")
        else:
            if current is not None:
                raise CDPError("指定端口被占用，未启动登录窗口")
            result = instances.launch(port, True)
            if not result["ok"]:
                raise CDPError(result["error"])
            identity = instances.verified_identity(port)
            if not result.get("started") or identity[0] != result["pid"]:
                raise CDPError("登录实例已变化，未退出")
            _login_reference(port, identity)
        desktop.ensure_single_window(port, identity[0], False)
        print("请在专用豆包窗口登录并停留在空白页。确认登录后将正常退出此窗口并在后台启动。"
              "按 Ctrl+C 可停止等待。", file=sys.stderr, flush=True)
        stable = 0
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if win_listener.identity(port) != identity:
                raise CDPError("登录窗口已退出或发生变化，请核对后再试")
            try:
                stable = stable + 1 if _logged_in(port) else 0
            except CDPError:
                stable = 0
            if stable >= 3:
                _close(port, identity, login=True)
                return
            time.sleep(1.5)
        raise CDPError("五分钟内未确认登录，保留当前窗口。登录后可再次运行 --login")


def manage(login):
    """Local console only. No automatic visible launch in any MCP tool."""
    port = port_number(os.environ.get("DOUBAO_CDP_PORT", "9444"))
    if port == 9222:
        raise CDPError("专用后台禁止使用主端口 9222")
    with _mode(port, True), window_lock(port):
        owner = win_listener.identity(port)
        resume = None
        if owner is not None:
            # A previous --login may have been interrupted while waiting for the user.
            pid = instances._owner(port, *instances._target(port, True, None))
            if pid != owner[0]:
                raise CDPError("专用客户端归属不符")
            try:
                desktop.verify(port, pid)
            except CDPError:
                if not login:
                    raise
                resume = owner
            else:
                if login:
                    if _logged_in(port):
                        return dict(ok=True, port=port, desktop_verified=True, logged_in=True, started=False)
                    if DoubaoCDP(port=port).status().get("logged_in") is not False:
                        raise CDPError("后台登录状态暂未确认，请稍后重试，已保留当前实例")
                _close(port, owner)
        if not login:
            return dict(ok=True, port=port, stopped=owner is not None)
        _login(port, resume)
        result = instances.launch(port, True)
        if not result["ok"]:
            return result
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if _logged_in(port):
                    return dict(ok=True, port=port, desktop_verified=True, logged_in=True, started=True)
            except CDPError:
                pass
            time.sleep(1.5)
        raise CDPError("后台桌面已启动，尚未确认登录，请用 doubao_status 复核")
