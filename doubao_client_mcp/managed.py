"""Opt-in, process-bound Windows idle watcher. No login, launch or forced exit here."""
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import NamedTuple, Optional

from . import idle, instances, runtime, win_listener
from .cdp_client import CDPError

DEFAULT_SECONDS = 1800
# The port can be live well before a cold Windows client has an input box.
COLD_READY_SECONDS = 120
BLOCK_REASONS = frozenset({"pending_tasks", "draft", "dialog", "choices", "generating",
                           "attachment", "page", "update", "lease", "check_failed"})
_CHECK_ERRORS = (OSError, RuntimeError, ValueError, sqlite3.Error)
_seconds = None


@contextmanager
def session(timeout):
    """One CLI/stdio host, including its entire pool of dispatch threads."""
    global _seconds
    previous, _seconds = _seconds, timeout
    try:
        yield
    finally:
        _seconds = previous


def seconds():
    return _seconds


def track_slow_start(bind, previous, result, port):
    """A verified new process may finish loading after the caller's budget."""
    if (bind is not None and previous is None and result.get("started") and result.get("status") == "not_ready"
            and result.get("desktop_verified") and result.get("isolated") and result.get("port") == port):
        bind(None, result.get("pid"))


@lru_cache(maxsize=1)
def _api():
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    kernel.CreateEventW.restype = wt.HANDLE
    kernel.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    kernel.OpenEventW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.CloseHandle.restype = wt.BOOL
    return kernel


def _name(port, owner):
    return r"Local\DoubaoMCP-Idle-%d-%d-%d" % (port, *owner)


def running(port, owner):
    api = _api()
    handle = api.OpenEventW(0x00100000, False, _name(port, owner))
    if handle:
        api.CloseHandle(handle)
        return True
    if ct.get_last_error() != 2:  # ERROR_FILE_NOT_FOUND
        raise ct.WinError(ct.get_last_error())
    return False


@contextmanager
def _singleton(port, owner):
    # The event is never inherited. Even a crashed watcher releases it.
    api = _api()
    ct.set_last_error(0)
    handle = api.CreateEventW(None, True, False, _name(port, owner))
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        yield ct.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    finally:
        api.CloseHandle(handle)


def _policy(port, owner):
    with runtime.database() as db:
        row = db.execute("SELECT m.seconds,a.stamp,a.attempted FROM managed_idle m "
                         "LEFT JOIN idle_activity a USING(port,pid,created) "
                         "WHERE m.port=? AND m.pid=? AND m.created=?", (port, *owner)).fetchone()
    if row is None:
        return None
    timeout = int(row["seconds"])
    if timeout <= 0:
        raise ValueError("Invalid managed idle interval")
    return timeout, row["stamp"], row["attempted"]


def _command(port, owner):
    # Resolve the package and websocket-client from this interpreter, including
    # source checkouts and --user installs. Never import code from the caller's cwd.
    import websocket
    code = ("import sys; sys.path[:0]=sys.argv[1:3]; "
            "from doubao_client_mcp.managed import _worker; "
            "_worker(int(sys.argv[3]), (int(sys.argv[4]), int(sys.argv[5])))")
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
            str(Path(__file__).resolve().parents[1]), str(Path(websocket.__file__).resolve().parents[1]),
            str(port), str(owner[0]), str(owner[1])]


def arm(timeout, port):
    """After record_activity, while the caller owns the same per-port window lock."""
    if idle._port(timeout) != port:
        raise CDPError("托管实例端口不符")
    owner = instances.verified_identity(port)
    with idle._activity() as db:
        if not db.execute("SELECT 1 FROM idle_activity WHERE port=? AND pid=? AND created=?",
                          (port, *owner)).fetchone():
            raise CDPError("活动记录与专用实例不匹配")
        db.execute("CREATE TABLE IF NOT EXISTS managed_idle (port INTEGER PRIMARY KEY, "
                   "pid INTEGER, created INTEGER, seconds TEXT)")
        db.execute("INSERT OR REPLACE INTO managed_idle VALUES (?,?,?,?)", (port, *owner, str(timeout)))
    if running(port, owner):
        return
    env = dict(os.environ, DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1", DOUBAO_CDP_PORT=str(port),
               DOUBAO_MCP_STATE_DIR=str(runtime.config_root()))
    if env.get("DOUBAO_MCP_LOCK_DIR"):
        env["DOUBAO_MCP_LOCK_DIR"] = str(Path(env["DOUBAO_MCP_LOCK_DIR"]).resolve())
    child = subprocess.Popen(_command(port, owner), cwd=str(Path(__file__).resolve().parent),
                             env=env, creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and child.poll() is None:
        if running(port, owner):
            return
        time.sleep(.05)
    if not running(port, owner):
        raise CDPError("专用实例空闲计时器未启动")


def _report(port, owner, status, timeout, reason=None, activity=None):
    # Fixed local metadata only. Do not log conversations, arguments or exception text.
    try:
        path = runtime.state_dir() / ("managed-%d-%d.tmp" % (port, os.getpid()))
        data = dict(at=time.time(), status=status, port=port, seconds=timeout,
                    target=owner[0], created=owner[1], worker=os.getpid())
        if isinstance(reason, str) and reason in BLOCK_REASONS:
            data["reason"] = reason
            if type(activity) in (float, int):
                data["activity"] = activity
        path.write_text(json.dumps(data) + "\n", encoding="ascii")
        os.replace(path, path.with_name("managed-%d.json" % port))
    except (OSError, ValueError, RuntimeError):
        pass


class _Tick(NamedTuple):
    status: str
    delay: float
    timeout: Optional[int]
    reason: Optional[str] = None
    activity: Optional[float] = None


def _tick(port, owner, exited):
    policy = _policy(port, owner)
    if not policy or win_listener.identity(port) != owner:
        return _Tick("detached", 0, None)
    timeout, stamp, attempted = policy
    # These are scheduling hints only. The authoritative decision always
    # re-reads identity, activity, update state, leases and jobs under the lock.
    now = time.monotonic()
    if attempted:
        return _Tick("attempted", min(30, timeout), timeout)
    if stamp is not None and 0 <= now - stamp < timeout:
        elapsed = now - stamp
        # Bound the wait before mixing an arbitrary-size CLI integer with a float.
        return _Tick("tracking", (30 if timeout > elapsed + 30 else timeout - elapsed), timeout)

    def cancel():
        if exited(0):
            return True
        current = _policy(port, owner)
        return not current or current[0] != timeout

    try:
        result = idle.release_if_idle(timeout, cancel, expected_owner=owner)
    except _CHECK_ERRORS:
        # Keep the binding if it was available. The durable attempted bit still
        # takes precedence over this diagnostic after an uncertain request.
        return _Tick("protected", 30, timeout, "check_failed", stamp)
    # Never attribute a past refusal to a new activity interval.
    reason = result.get("reason")
    return _Tick(result["status"], min(30, timeout), timeout, reason, stamp if reason else None)


def _worker(port, owner):
    if idle._port(DEFAULT_SECONDS) != port:
        return
    with win_listener.watch_exit(owner) as exited, _singleton(port, owner) as first:
        if not first:
            return
        previous = None
        while not exited(0):
            try:
                tick = _tick(port, owner, exited)
            except _CHECK_ERRORS:
                tick = _Tick("protected", 30, None, "check_failed")
            state = (tick.status, tick.timeout, tick.reason, tick.activity)
            if state != previous:
                _report(port, owner, *state)
                previous = state
            if tick.status in {"stopped", "detached", "absent"}:
                return
            if exited(max(1, int(tick.delay * 1000))):
                break
        _report(port, owner, "exited", None)
