"""Identify a loopback listener and observe exit without controlling the process."""
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from functools import lru_cache
import socket
import struct
import sys
from typing import Optional, Tuple


_TCP_TABLE_OWNER_PID_LISTENER = 3
_ERROR_INSUFFICIENT_BUFFER = 122
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_WAIT_FAILED = 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF
_MIB_TCP_STATE_LISTEN = 2
# tcpmib.h MIB_TCP{,6}ROW_OWNER_PID. Skip the remote endpoint.
_ROW4 = struct.Struct("<I4sI8xI")
_ROW6 = struct.Struct("<16sII24xII")


@lru_cache(maxsize=1)
def _api():
    if sys.platform != "win32":
        raise OSError("监听进程核验仅支持 Windows")
    table = ct.WinDLL("iphlpapi").GetExtendedTcpTable
    table.argtypes = [ct.c_void_p, ct.POINTER(wt.DWORD), wt.BOOL, wt.ULONG, ct.c_int, wt.ULONG]
    table.restype = wt.DWORD
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.GetProcessTimes.argtypes = [wt.HANDLE] + [ct.POINTER(wt.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wt.BOOL
    kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel.WaitForSingleObject.restype = wt.DWORD
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.CloseHandle.restype = wt.BOOL
    return table, kernel


def _scan(buf, size, family, port):
    """Parse only rows for port. The port occupies the first two bytes in network order."""
    ipv6 = family == socket.AF_INET6
    row = _ROW6 if ipv6 else _ROW4
    port_offset = 20 if ipv6 else 8
    if not 4 <= size <= len(buf):
        raise OSError("Windows 监听表长度无效")
    count, = struct.unpack_from("<I", buf)
    if 4 + count * row.size > size:
        raise OSError("Windows 监听表不完整")
    owner = None
    for offset in range(4, 4 + count * row.size, row.size):
        if struct.unpack_from("!H", buf, offset + port_offset)[0] != port:
            continue
        if ipv6:
            addr, scope, _, state, pid = row.unpack_from(buf, offset)
            local = addr == b"\0" * 15 + b"\1" and scope == 0
        else:
            state, addr, _, pid = row.unpack_from(buf, offset)
            local = addr == b"\x7f\0\0\1"
        if (not local or state != _MIB_TCP_STATE_LISTEN or not pid
                or owner is not None and owner != pid):
            raise OSError("目标端口存在非回环监听、冲突进程或无效的监听记录")
        owner = pid
    return owner


def _query(family, port):
    table, _ = _api()
    # Retry if more listeners appear between sizing and filling the buffer.
    size = wt.DWORD(4096)
    for _ in range(5):
        buf = ct.create_string_buffer(size.value)
        try:
            error = table(buf, ct.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
            if error == _ERROR_INSUFFICIENT_BUFFER:
                continue
            if error:
                raise ct.WinError(error)
            return _scan(buf, size.value, family, port)
        finally:
            # Also discard unrelated rows on failure, including retained tracebacks.
            ct.memset(buf, 0, len(buf))
    raise OSError("Windows 监听表反复变化，无法核验端口")


def _owner(port):
    pid = _query(socket.AF_INET, port)
    ipv6 = _query(socket.AF_INET6, port)
    if ipv6 is not None and ipv6 != pid:
        raise OSError("目标端口缺少 IPv4 回环监听或两种地址的所属进程不同")
    return pid


@contextmanager
def _process(pid, access):
    _, kernel = _api()
    handle = kernel.OpenProcess(access, False, pid)
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        created, exited, system, user = (wt.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ct.byref(created), ct.byref(exited),
                                      ct.byref(system), ct.byref(user)):
            raise ct.WinError(ct.get_last_error())
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        if not ticks:
            raise OSError("无法确认进程的创建时间")
        yield kernel, handle, ticks
    finally:
        if not kernel.CloseHandle(handle):
            raise ct.WinError(ct.get_last_error())


def identity(port: int) -> Optional[Tuple[int, int]]:
    """Return (PID, raw creation FILETIME) or None for a confirmed free port.

    Both TCP families must be readable. Call before and after connecting and
    compare against the identity of the independently verified client.
    """
    if type(port) is not int or not 1 <= port <= 65535:
        raise OSError("端口必须是 1 至 65535 的整数")
    pid = _owner(port)
    if pid is None:
        return None
    with _process(pid, _PROCESS_QUERY_LIMITED_INFORMATION) as (_kernel, _handle, ticks):
        if _owner(port) != pid:
            raise OSError("端口归属已变更")
        return pid, ticks


@contextmanager
def watch_exit(identity: Tuple[int, int]):
    """Pin a live process and yield exited(milliseconds). Never request termination."""
    if not isinstance(identity, tuple) or len(identity) != 2:
        raise OSError("缺少进程 ID 和创建时间")
    pid, expected = identity
    if (type(pid) is not int or not 0 < pid < 2**32
            or type(expected) is not int or not 0 < expected < 2**64):
        raise OSError("进程 ID 或创建时间无效")
    with _process(pid, _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION) as (kernel, handle, ticks):
        if expected != ticks:
            raise OSError("进程创建时间不匹配，无法确认目标实例")

        def exited(milliseconds):
            if handle is None:
                raise OSError("进程观察已结束")
            if type(milliseconds) is not int or not 0 <= milliseconds < _INFINITE:
                raise OSError("等待时间必须是有限的非负整数毫秒数")
            result = kernel.WaitForSingleObject(handle, milliseconds)
            if result == _WAIT_OBJECT_0:
                return True
            if result == _WAIT_TIMEOUT:
                return False
            if result == _WAIT_FAILED:
                raise ct.WinError(ct.get_last_error())
            raise OSError("进程等待状态异常")

        if exited(0):
            raise OSError("目标进程已经退出")
        try:
            yield exited
        finally:
            # An escaped callback must not operate on a subsequently reused handle.
            handle = None
