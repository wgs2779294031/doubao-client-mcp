"""Win32 desktop isolation for one Windows client. Never change the input desktop.

This separates windows, not users, files, clipboard contents or application permissions.
All handles are scoped to a single operation. Nothing is installed as a service.
"""
import contextlib
import ctypes as ct
from ctypes import wintypes as wt
import subprocess
import sys

from .cdp_client import CDPError


class _Startup(ct.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", ct.c_void_p), ("hStdInput", wt.HANDLE),
        ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
    ]


class _Process(ct.Structure):
    _fields_ = [
        ("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)
    ]


def _name(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise CDPError("独立桌面端口无效")
    return f"DoubaoMCP-{port}"


def _failed(message):
    raise CDPError(f"{message}（Windows {ct.get_last_error()}），不会切换到前台")


class _API:
    """Bind explicit pointer-sized types. Only loaded on Windows."""
    def __init__(self):
        if sys.platform != "win32":
            raise CDPError("独立桌面仅支持 Windows")
        user = ct.WinDLL("user32", use_last_error=True)
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        self.callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def bind(fn, restype, *args):
            fn.restype, fn.argtypes = restype, list(args)
            return fn

        handle, word, ptr, ok = wt.HANDLE, wt.DWORD, ct.c_void_p, wt.BOOL
        self.station = bind(user.GetProcessWindowStation, handle)
        self.open_input = bind(user.OpenInputDesktop, handle, word, ok, word)
        self.open = bind(user.OpenDesktopW, handle, wt.LPCWSTR, word, ok, word)
        self.create = bind(user.CreateDesktopW, handle, wt.LPCWSTR, ptr, ptr, word, word, ptr)
        self.info = bind(user.GetUserObjectInformationW, ok, handle, ct.c_int, ptr, word,
                         ct.POINTER(word))
        self.close = bind(user.CloseDesktop, ok, handle)
        self.enum = bind(user.EnumDesktopWindows, ok, handle, self.callback, wt.LPARAM)
        self.owner = bind(user.GetWindowThreadProcessId, word, wt.HWND, ct.POINTER(word))
        self.start = bind(kernel.CreateProcessW, ok, wt.LPCWSTR, wt.LPWSTR, ptr, ptr,
                          ok, word, ptr, wt.LPCWSTR, ct.POINTER(_Startup), ct.POINTER(_Process))
        self.release = bind(kernel.CloseHandle, ok, handle)

    def name(self, obj):
        buf, size = ct.create_unicode_buffer(256), wt.DWORD()
        if not obj or not self.info(obj, 2, buf, ct.sizeof(buf), ct.byref(size)) or not buf.value:
            _failed("无法核对窗口站或桌面名称")
        return buf.value.casefold()

    def ensure_inactive(self, name, pid=None):
        if self.name(self.station()) != "winsta0":
            raise CDPError("当前进程不在交互式窗口站，无法验证独立桌面")
        desk = self.open_input(0, False, 0x0041 if pid else 0x0001)
        if not desk:
            _failed("无法核对当前输入桌面")
        try:
            if self.name(desk) == name.casefold():
                raise CDPError("目标桌面正在接收用户输入，已中止")
            if pid is not None and self.name(desk) != "default" and self.has_window(desk, pid):
                raise CDPError("目标客户端在当前输入桌面上也有窗口，拒绝连接")
        finally:
            self.close(desk)

    def has_window(self, desk, pid):
        found = []

        @self.callback
        def inspect(hwnd, unused):
            owner = wt.DWORD()
            if self.owner(hwnd, ct.byref(owner)) and owner.value == pid:
                found.append(True)
            return True

        ct.set_last_error(0)
        if not self.enum(desk, inspect, 0) and ct.get_last_error():
            _failed("无法核对独立桌面窗口")
        return bool(found)


@contextlib.contextmanager
def spawn(args, port):
    """Keep the desktop alive until the child has connected. No interactive fallback."""
    api = _API()
    name = _name(port)
    api.ensure_inactive(name)
    # READOBJECTS | CREATEWINDOW | ENUMERATE | WRITEOBJECTS, no switch permission.
    desk = api.create(name, None, None, 0, 0x00C3, None)
    if not desk:
        _failed("创建独立桌面失败")
    try:
        if api.name(desk) != name.casefold():
            raise CDPError("创建的桌面与请求不符")
        api.ensure_inactive(name)
        si = _Startup()
        si.cb = ct.sizeof(si)
        si.lpDesktop = "WinSta0\\" + name
        proc = _Process()
        command = ct.create_unicode_buffer(subprocess.list2cmdline(args))
        # No inherited desktop handles or stdio. CREATE_NO_WINDOW suppresses a console.
        if not api.start(args[0], command, None, None, False, 0x08000000, None, None,
                         ct.byref(si), ct.byref(proc)):
            _failed("独立桌面启动失败")
        api.release(proc.thread)
        try:
            yield proc.pid
        finally:
            api.release(proc.process)
    finally:
        api.close(desk)


def verify(port, pid):
    """Require proof that the matching client owns a window on our inactive desktop."""
    api = _API()
    name = _name(port)
    api.ensure_inactive(name)
    desk = api.open(name, 0, False, 0x0041)
    if not desk:
        _failed("未找到指定独立桌面")
    try:
        if api.name(desk) != name.casefold() or not api.has_window(desk, pid):
            raise CDPError("未确认调试端口所属进程在独立桌面上有窗口，拒绝连接")
        default = api.open("Default", 0, False, 0x0041)
        if not default:
            _failed("无法排除前台窗口")
        try:
            if api.has_window(default, pid):
                raise CDPError("目标客户端在默认桌面上也有窗口，拒绝连接")
        finally:
            api.close(default)
        api.ensure_inactive(name, pid)
    finally:
        api.close(desk)


def ensure_single_window(port, pid, background):
    """Reject extra windows, native dialogs and a disabled owner before a normal exit."""
    api = _API()
    name = _name(port) if background else "Default"
    desk = api.open(name, 0, False, 0x0041)
    if not desk:
        _failed("无法核对专用客户端窗口")
    try:
        user = ct.WinDLL("user32", use_last_error=True)
        user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
        user.GetWindowLongW.argtypes = [wt.HWND, ct.c_int]
        user.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
        user.MonitorFromWindow.restype = wt.HANDLE
        user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
        user.IsWindowVisible.argtypes = user.IsWindowEnabled.argtypes = [wt.HWND]
        main, blocked = [], []

        @api.callback
        def inspect(hwnd, unused):
            owner = wt.DWORD()
            if (api.owner(hwnd, ct.byref(owner)) and owner.value == pid
                    and user.IsWindowVisible(hwnd)):
                cls, rect = ct.create_unicode_buffer(256), wt.RECT()
                if (not user.GetClassNameW(hwnd, cls, len(cls))
                        or not user.GetWindowRect(hwnd, ct.byref(rect))
                        or not user.IsWindowEnabled(hwnd) or cls.value == "#32770"):
                    blocked.append(True)
                elif rect.right - rect.left > 65 or rect.bottom - rect.top > 65:
                    # Ignore small input indicators and the launcher's floating icon.
                    if cls.value != "Chrome_WidgetWin_1":
                        blocked.append(True)
                    elif (user.GetWindowLongW(hwnd, -20) & 0x88 == 0x88
                          and not user.MonitorFromWindow(hwnd, 0)):
                        # The client's launcher is a topmost tool window parked off all monitors.
                        pass
                    else:
                        main.append(True)
            return True

        if (not api.enum(desk, inspect, 0) or blocked or len(main) > 1
                or (not background and len(main) != 1) or not api.has_window(desk, pid)):
            raise CDPError("专用客户端有额外窗口、对话框或无法确认归属，未退出")
    finally:
        api.close(desk)


def on_desktop(port, operation):
    """Run a Windows lifecycle query on a fresh thread. Never switch the input desktop."""
    from concurrent.futures import ThreadPoolExecutor

    def run():
        api = _API()
        name = _name(port)
        api.ensure_inactive(name)
        user = ct.WinDLL("user32", use_last_error=True)
        user.GetThreadDesktop.argtypes = [wt.DWORD]
        user.GetThreadDesktop.restype = wt.HANDLE
        user.SetThreadDesktop.argtypes = [wt.HANDLE]
        thread = ct.WinDLL("kernel32").GetCurrentThreadId()
        previous = user.GetThreadDesktop(thread)
        desk = api.open(name, 0, False, 0x00C3)
        if not desk:
            _failed("无法访问独立桌面")
        try:
            if not previous or not user.SetThreadDesktop(desk):
                _failed("无法核验独立桌面的客户端")
            try:
                if api.name(user.GetThreadDesktop(thread)) != name.casefold():
                    raise CDPError("线程桌面不匹配，未退出")
                return operation()
            finally:
                if not user.SetThreadDesktop(previous):
                    _failed("独立桌面线程清理失败，请复核客户端状态")
        finally:
            api.close(desk)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run).result()
