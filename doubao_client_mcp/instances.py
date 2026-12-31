"""Windows desktop startup. No switching of the MCP host's selected port."""
import contextlib
import ctypes
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit

from .cdp_client import CancelledError, CDPError, CLIENT_EXE, DEFAULT_CDP_PORT
from . import desktop, win_listener
from .config import background_desktop, port_number, requires_verification
from .runtime import config_root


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


@lru_cache(maxsize=8)
def _command(pid, created):
    """Cache only a single process lifetime, not a reusable numeric PID or port."""
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=PROCESS_ID"
[PSCustomObject]@{exe=$proc.ExecutablePath; command=$proc.CommandLine} | ConvertTo-Json -Compress
""".replace("PROCESS_ID", str(int(pid)))
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    proc = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, check=True, timeout=30, creationflags=0x08000000)
    row = json.loads(proc.stdout.decode("utf-8-sig"))
    if not row["exe"] or not row["command"]:
        raise CDPError("无法核对端口所属进程")
    return Path(row["exe"]), tuple(_argv(row["command"])[1:])


def _listener(port):
    """Inspect only the matching listener. A lookup failure is not a free port."""
    try:
        owner = win_listener.identity(port)
        if owner is None:
            return None
        exe, args = _command(*owner)
        if win_listener.identity(port) != owner:
            raise CDPError("核验期间端口所属进程已变更，未连接客户端")
        return owner[0], exe, args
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
        profile = config_root(create=False).resolve() / "profiles" / str(port)
        if profile.resolve() != profile:
            raise CDPError("独立配置目录被重定向，未启动")
    return exe.resolve(), profile


def _owner(port, exe, profile):
    owner = _listener(port)
    if owner is None:
        return None
    pid, image, args = owner

    def flags(name):
        return [arg.partition("=")[2] for arg in args if arg.partition("=")[0].casefold() == name]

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
    if requires_verification() and (port != port_number() or not isolated):
        raise CDPError("只允许连接配置的独立实例")
    pid = _owner(port, *_target(port, isolated, executable))
    if pid is None:
        raise CDPError(f"目标实例未在端口 {port} 监听，请先启动")
    if background_desktop():
        desktop.verify(port, pid)
    return pid


def verified_identity(port):
    """Pin creation time as well as PID across a connection, not just across a lookup."""
    try:
        reference = win_listener.identity(port)
        pid = verify_instance(port, isolated=True)
        if not reference or reference[0] != pid or reference != win_listener.identity(port):
            raise CDPError("核验期间专用进程已变化，拒绝继续")
        return reference
    except OSError as exc:
        raise CDPError("未能确认独立实例身份") from exc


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


def _update_entry(path, directory=False):
    """Reject reparse points (including Windows junctions) before descending."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("unexpected update entry")
    return info


def _update_json(path):
    if _update_entry(path) is None:
        return None
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("oversized update metadata")
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError("invalid update metadata")
    return record


def _app_version(folder):
    # The embedded Chromium file version can be identical across Doubao releases.
    manifest = _update_json(folder / "manifest.json")
    if manifest is None:
        return None
    version = manifest.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,10}){1,3}", version):
        raise ValueError("unknown app version")
    parts = tuple(map(int, version.split(".")))
    return parts + (0,) * (4 - len(parts))


def _staged_update(exe):
    if exe.parent.name.casefold() != "app":
        return False
    folder = exe.parent.parent / "update"
    if _update_entry(folder, directory=True) is None:
        return False
    staged = _update_entry(folder / "Doubao.exe")
    if staged is None:
        return False
    current, candidate = _app_version(exe.parent), _app_version(folder)
    if current != candidate:
        # A swap can leave an older backup with a newer filesystem timestamp.
        return current is None or candidate is None or candidate > current
    return staged.st_mtime_ns > exe.stat().st_mtime_ns


def _update_pending(exe, profile):
    """Best-effort preflight. Never follow paths supplied by an update record."""
    try:
        if profile.resolve() != profile or _staged_update(exe):
            return True
        record = _update_json(profile / "saman_update_info")
        if record is None:
            return False
        # Other fields (e.g. block lists and release notes) can be historical.
        idle = {"vulcan_update_is_running": False,
                "vulcan_update_installed_latest_version": "",
                "vulcan_update_latest_version_install_path": ""}
        if not record.keys() & idle.keys():
            return True  # empty or unrecognised schema
        return any(type(record[key]) is not type(value) or record[key] != value
                   for key, value in idle.items() if key in record)
    except (OSError, ValueError, RuntimeError):
        return True


def _unused_profile(exe, profile):
    """A second launch with a profile in use could bring an existing window forward."""
    _inspect_clients(exe, profile, launching=True)


def check_update_safe(exe, profile):
    """Idle release can also trigger an update of the shared installation."""
    _inspect_clients(exe, profile, launching=False)


def _inspect_clients(exe, profile, launching):
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$rows = @(Get-CimInstance Win32_Process -Filter "Name='Doubao.exe'" |
    Where-Object { $_.CommandLine -notmatch '(?:^|\s)--type=' } |
    ForEach-Object { [PSCustomObject]@{exe=$_.ExecutablePath; command=$_.CommandLine} })
# Do not collect command lines from other applications' updaters.
$rows += @(Get-CimInstance Win32_Process -Filter "Name='update.exe'" -Property ExecutablePath |
    Where-Object { $_.ExecutablePath } |
    ForEach-Object { [PSCustomObject]@{updater=$_.ExecutablePath} })
ConvertTo-Json -InputObject $rows -Compress
"""
    if exe.name.casefold() != "doubao.exe":
        raise CDPError("后台启动仅支持豆包客户端")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, check=True, timeout=30, creationflags=0x08000000)
        rows = json.loads(result.stdout.decode("utf-8-sig"))
        if not isinstance(rows, list):
            raise ValueError("invalid process snapshot")
        install = exe.parent.parent if exe.parent.name.casefold() == "app" else exe.parent
        local = os.getenv("LOCALAPPDATA")
        clients = False
        for proc in rows:
            if "updater" in proc:
                path = Path(proc["updater"])
                shared = (path.parent == profile / "update_data" or path.parent == install
                          or (install != install.parent and install in path.parents))
                if not shared and local and path.parent.name.casefold() == "update_data":
                    # User Data may be a junction. Compare paths only.
                    main = Path(local) / "Doubao" / "User Data"
                    shared = path.parent.parent in (main, main.resolve())
                if shared:
                    raise CDPError("豆包更新程序正在运行，请等待更新结束后重试")
                continue
            clients = True
            if not launching:
                continue
            if not proc["exe"] or not proc["command"]:
                raise CDPError("有豆包进程无法核实配置目录，已停止后台启动")
            args = _argv(proc["command"])[1:]
            for i, arg in enumerate(args):
                key, sep, value = arg.partition("=")
                if key.casefold() in ("--user-data-dir", "--remote-debugging-port"):
                    if not sep:
                        value = args[i + 1]
                    if key.casefold() == "--remote-debugging-port":
                        if value.lstrip("0") == profile.name:
                            raise CDPError("已有豆包使用目标调试端口，未重复启动")
                    elif not value or Path(value).resolve() == profile:
                        raise CDPError("专用配置正在使用，请正常退出该实例后再试")
        if (not launching or clients) and _update_pending(exe, profile):
            raise CDPError("检测到待更新或无法核实更新状态。豆包升级可能关闭其他窗口，已暂停操作。"
                           "请保存工作，待更新完成后用 doubao_status 核对")
    except CDPError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError, RuntimeError) as exc:
        raise CDPError("无法核对后台配置目录占用，已暂停操作") from exc


def launch(port=None, isolated=None, executable=None, cancel=None):
    """Called under the per-port lock. Fail closed, never move or stop a running client."""
    def checkpoint():
        if cancel and cancel():
            raise CancelledError("启动检查已取消，不会关闭已启动的客户端")

    try:
        checkpoint()
        background = background_desktop()
        if isolated is None:
            isolated = requires_verification()
        port = port_number(port)
        if requires_verification() and (port != port_number() or not isolated):
            raise CDPError("只允许启动当前配置的独立实例")
        exe, profile = _target(port, isolated, executable)
        pid = _owner(port, exe, profile)
        started = pid is None
        with contextlib.ExitStack() as stack:
            creator = None
            if started:
                checkpoint()
                args = [str(exe), f"--remote-debugging-port={port}"]
                if profile is not None:
                    config_root()
                    profile.mkdir(parents=True, exist_ok=True)
                    args.append(f"--user-data-dir={profile}")
                    if background or exe.name.casefold() == "doubao.exe":
                        before = exe.stat()
                        _unused_profile(exe, profile)
                        checkpoint()
                        # The process snapshot can take seconds. Detect a swap or
                        # a competing startup before creating another process.
                        after = exe.stat()
                        if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
                            raise CDPError("启动检查期间豆包程序发生变化，请待更新完成后重试")
                        if profile.resolve() != profile or _listener(port) is not None:
                            raise CDPError("启动检查期间配置目录或端口发生变化，未启动")
                if background:
                    creator = stack.enter_context(desktop.spawn(args, port))
                else:
                    child = subprocess.Popen(args, creationflags=0x00000008, close_fds=True)
                    if isolated:
                        creator = child.pid
            deadline = time.monotonic() + (90 if isolated else 30)
            last_error = None
            while True:
                checkpoint()
                if pid is not None:
                    if creator is not None and creator != pid:
                        raise CDPError("独立实例实际启动进程与端口所属进程不符，拒绝连接。"
                                       "若刚完成客户端更新，请稍后用 doubao_status 重新核验")
                    if background:
                        try:
                            desktop.verify(port, pid)
                        except CDPError as exc:
                            if not started:
                                raise
                            last_error = exc
                            pid = None
                    if pid is not None and _ready(port) and _owner(port, exe, profile) == pid:
                        if background:
                            desktop.verify(port, pid)
                        message = "已启动" if started else "目标实例已在运行"
                        if background:
                            message += "。独立桌面已核验，未切换用户桌面"
                        if isolated:
                            message += "。独立配置首次使用需自行登录"
                        if port != port_number():
                            message += f"。当前 MCP 未切换，请设置 DOUBAO_CDP_PORT={port} 和相应的实例模式后重启 MCP"
                        message += "。调试端口已就绪，发送前请用 doubao_status 确认 usable"
                        return {"ok": True, "cdp_ready": True, "started": started, "port": port,
                                "isolated": isolated, "desktop_verified": background,
                                "desktop": "background" if background else "interactive",
                                "pid": pid, "msg": message}
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.5)
                checkpoint()
                pid = _owner(port, exe, profile)
            raise last_error or CDPError("指定端口的 CDP 未就绪，请检查启动参数，未关闭任何进程")
    except CancelledError:
        raise
    except (CDPError, OSError, TypeError, ValueError) as exc:
        return {"ok": False, "port": port, "error": str(exc)}
