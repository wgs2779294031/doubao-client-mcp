"""Windows desktop startup. No switching of the MCP host's selected port."""
import ctypes
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit

from .cdp_client import CancelledError, CDPError, CLIENT_EXE, DEFAULT_CDP_PORT
from .runtime import port_number, state_dir


def _argv(command):
    """Use Windows quoting rules for paths with spaces and non-ASCII characters."""
    split = ctypes.windll.shell32.CommandLineToArgvW
    split.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    split.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    args = split(command, ctypes.byref(count))
    if not args:
        raise CDPError("无法解析监听进程启动参数")
    try:
        return args[:count.value]
    finally:
        release = ctypes.windll.kernel32.LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(args)


def _listener(port):
    """Inspect only the matching listener. A lookup failure is not a free port."""
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$rows = @(Get-CimInstance -Namespace root/StandardCimv2 -ClassName MSFT_NetTCPConnection -Filter "LocalPort=PORT_NUMBER AND State=2")
$items = foreach ($row in $rows) {
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $row.OwningProcess)
    [PSCustomObject]@{ address=$row.LocalAddress; pid=$row.OwningProcess;
        exe=$proc.ExecutablePath; command=$proc.CommandLine }
}
ConvertTo-Json -InputObject @($items) -Compress
""".replace("PORT_NUMBER", str(int(port)))
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        proc = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, check=True, timeout=30, creationflags=0x08000000)
        rows = json.loads(proc.stdout.decode("utf-8-sig"))
        if rows == []:
            return None
        if (not isinstance(rows, list) or not rows
                or len({row["pid"] for row in rows}) != 1
                or {row["address"] for row in rows} not in
                ({"127.0.0.1"}, {"127.0.0.1", "::1"})):
            raise CDPError("端口已被其他监听器占用或不是本机回环地址")
        row = rows[0]
        if not row["exe"] or not row["command"]:
            raise CDPError("无法核对端口所属进程")
        return row["pid"], Path(row["exe"]), _argv(row["command"])[1:]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise CDPError("无法核对 Windows 端口归属，未连接客户端") from exc


def _target(port, isolated, executable):
    if type(isolated) is not bool:
        raise CDPError("isolated 应为布尔值")
    if isolated and port == DEFAULT_CDP_PORT:
        raise CDPError("独立实例需指定非主端口，例如 9333")
    if sys.platform != "win32":
        raise CDPError("客户端启动和端口归属核对仅支持 Windows")
    exe = Path(executable or CLIENT_EXE).expanduser()
    if not exe.is_absolute() or not exe.is_file():
        raise CDPError("未找到豆包客户端可执行文件")
    profile = None
    if isolated:
        profile = state_dir().resolve() / "profiles" / str(port)
        if profile.resolve() != profile:
            raise CDPError("独立配置目录被重定向，未启动")
    return exe.resolve(), profile


def _owner(port, exe, profile):
    owner = _listener(port)
    if owner is None:
        return None
    pid, image, args = owner

    def flags(name):
        return [arg.partition("=")[2] for arg in args if arg.partition("=")[0] == name]

    directories = flags("--user-data-dir")
    if (image.resolve() != exe or flags("--remote-debugging-port") != [str(port)]
            or (profile is None and directories)
            or (profile is not None and (len(directories) != 1
                                         or Path(directories[0]) != profile))):
        raise CDPError("端口所属程序、调试端口或配置目录与目标实例不符，未连接")
    return pid


def verify_instance(port=None, isolated=True, executable=None):
    """Check ownership before a later tool uses an isolated desktop."""
    port = port_number(port)
    pid = _owner(port, *_target(port, isolated, executable))
    if pid is None:
        raise CDPError(f"目标实例未在端口 {port} 监听，请先启动")
    return pid


def _ready(port):
    # Never follow redirects, consult proxy settings, or open a chat.
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/json/version")
        response = conn.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(65536))
        url = urlsplit(data["webSocketDebuggerUrl"])
        return (url.scheme == "ws" and url.hostname in ("127.0.0.1", "localhost")
                and url.port == port and url.path.startswith("/devtools/browser/"))
    except (OSError, HTTPException, TypeError, ValueError, KeyError):
        return False
    finally:
        conn.close()


def launch(port=None, isolated=False, executable=None, cancel=None):
    """Called under the server's per-port window lock. Never stop an existing process."""
    def checkpoint():
        if cancel and cancel():
            raise CancelledError("启动检查已取消，不会关闭已启动的客户端")

    try:
        checkpoint()
        port = port_number(port)
        exe, profile = _target(port, isolated, executable)
        pid = _owner(port, exe, profile)
        started = pid is None
        if started:
            checkpoint()
            args = [str(exe), f"--remote-debugging-port={port}"]
            if profile is not None:
                profile.mkdir(parents=True, exist_ok=True)
                args.append(f"--user-data-dir={profile}")
            subprocess.Popen(args, creationflags=0x00000008, close_fds=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            checkpoint()
            if pid is not None and _ready(port) and _owner(port, exe, profile) == pid:
                message = "已启动" if started else "目标实例已在运行"
                if isolated:
                    message += "。独立配置首次使用需自行登录"
                if port != port_number():
                    message += f"。当前 MCP 未切换，请设置 DOUBAO_CDP_PORT={port} 后重启 MCP"
                message += "。调试端口已就绪，发送前请用 doubao_status 确认 usable"
                return {"ok": True, "cdp_ready": True, "started": started, "port": port, "isolated": isolated,
                        "pid": pid, "msg": message}
            time.sleep(0.5)
            checkpoint()
            pid = _owner(port, exe, profile)
        raise CDPError("指定端口的 CDP 未就绪，请检查客户端启动参数；未关闭任何进程")
    except CancelledError:
        raise
    except (CDPError, OSError, TypeError, ValueError) as exc:
        return {"ok": False, "port": port, "error": str(exc)}
