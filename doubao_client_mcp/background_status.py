"""Read-only, point-in-time view of one configured Windows background desktop."""
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from . import instances, managed, runtime, task_snapshot, win_listener
from .config import background_desktop, port_number
from .cdp_client import CDPError


_REASONS = {
    "pending_tasks": "有未收取、待选择或送达待核对的任务",
    "draft": "输入区有未发送的草稿",
    "dialog": "客户端有待确认的弹窗",
    "choices": "客户端有待回答的选项",
    "generating": "客户端仍在处理任务",
    "attachment": "输入区有附件",
    "page": "页面未就绪或还有其他窗口",
    "update": "存在更新风险或无法核实更新状态",
    "lease": "队列或多步任务尚未释放窗口使用权",
    "check_failed": "未能安全确认退出条件",
    "attempted": "已请求正常退出或结果待核对，不会重复请求",
    "receipts_unknown": "无法核对本地回执",
}
_CHECK_ERRORS = (RuntimeError, OSError, ValueError, sqlite3.Error, OverflowError, subprocess.SubprocessError)


def _profile_processes(port):
    """Only count exact profile matches. A helper need not have a window or CDP."""
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$rows = @(Get-CimInstance Win32_Process -Filter "Name='Doubao.exe'" -Property CommandLine |
    ForEach-Object { $_.CommandLine })
ConvertTo-Json -InputObject $rows -Compress
"""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                            timeout=10, creationflags=0x08000000, capture_output=True, check=True)
    rows = json.loads(result.stdout.decode("utf-8-sig"))
    if not isinstance(rows, list) or not all(type(line) is str and line for line in rows):
        raise ValueError("incomplete profile snapshot")
    profile = runtime.config_root(create=False).resolve() / "profiles" / str(port)
    counts = {"clients": 0, "helpers": 0}
    for line in rows:
        args = instances._argv(line)[1:]
        for i, arg in enumerate(args):
            name, sep, value = arg.partition("=")
            if name.casefold() != "--user-data-dir":
                continue
            if not sep:
                value = args[i + 1] if i + 1 < len(args) else ""
            if value and Path(value) == profile:
                helper = any(a.casefold().startswith("--type=") for a in args)
                counts["helpers" if helper else "clients"] += 1
                break
    return counts


def _policy(port):
    # Use the same read-only path as receipts. The watcher uses a writable DB,
    # including when it needs to create or reset the activity table.
    with task_snapshot.read_database() as db:
        if db is None:
            return None
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "managed_idle" not in tables:
            return None
        row = db.execute("SELECT m.pid,m.created,m.seconds,a.stamp,a.attempted FROM managed_idle m "
                         "LEFT JOIN idle_activity a USING(port,pid,created) WHERE m.port=?", (port,)).fetchone()
        if not row:
            return None
        pid, created, raw, stamp, attempted = row
        if not (type(pid) is int and 0 < pid <= 0xffffffff and type(created) is int and created > 0
                and isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 4096
                and int(raw) > 0):
            raise ValueError("invalid timer binding")
        return (pid, created), int(raw), stamp, attempted


def _last_blocker(port, owner, seconds, stamp):
    # A worker report is historical. Never project it onto a new activity period,
    # even if the Windows PID and creation time have not changed.
    path = runtime.state_dir(create=False) / ("managed-%d.json" % port)
    try:
        with path.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("status") not in ("busy", "in_use", "protected"):
            return None
        reason = data.get("reason")
        if (not isinstance(reason, str) or reason not in managed.BLOCK_REASONS
                or (data.get("port"), data.get("target"), data.get("created")) != (port, *owner)
                or data.get("seconds") != seconds or data.get("activity") != stamp):
            return None
        return dict(code=reason, detail=_REASONS[reason])
    except (OSError, ValueError, KeyError, RecursionError):
        return None


def _timer(port, owner):
    timer = dict(state="unknown", configured_seconds=managed.seconds(), watcher_running=None,
                 timeout_seconds=None, elapsed_seconds=None, remaining_seconds=None, last_blocker=None)
    try:
        policy = _policy(port)
        # A registered worker can outlive a listener briefly during shutdown.
        if not owner:
            lingering = managed.running(port, policy[0]) if policy else False
            return dict(timer, state="detaching" if lingering else "inactive", watcher_running=lingering)
        live = managed.running(port, owner)
        timer["watcher_running"] = live
        if not policy or policy[0] != owner:
            return dict(timer, state="unbound" if live or managed.seconds() else "unmanaged")
        _, seconds, stamp, attempted = policy
        timer["timeout_seconds"] = seconds
        if not live:
            return dict(timer, state="watcher_missing")
        if attempted == 1:
            return dict(timer, state="attempted")
        now = time.monotonic()
        invalid = runtime.state_dir(create=False) / ("idle-%d.invalid" % port)
        if (attempted != 0 or type(stamp) not in (int, float) or not 0 <= stamp <= now or invalid.exists()):
            return dict(timer, state="invalid_activity")
        elapsed = math.floor(now - stamp)
        left = max(0, seconds - elapsed)
        timer.update(state="tracking" if left else "due", remaining_seconds=left, elapsed_seconds=elapsed)
        if not left:
            timer["last_blocker"] = _last_blocker(port, owner, seconds, stamp)
        return timer
    except _CHECK_ERRORS:
        return timer


def _lease(port):
    directory = runtime.state_dir(create=False)
    try:
        return any(p.name.startswith("idle-%d-" % port) and p.name.endswith(".lease")
                   for p in directory.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _page(probe):
    # tool_doubao_status can contain page text. Return only explicit boolean fields.
    try:
        result = probe()
        health = result.get("health") or {}
        if not (result.get("desktop_verified") and result.get("cdp_alive")) or result.get("error"):
            return None
        return dict(logged_in=result.get("logged_in") if type(result.get("logged_in")) is bool else None,
                    usable=result.get("usable") is True, loading=result.get("loading") is True,
                    dialog=bool(health.get("dialog")), choices=bool(health.get("options_panel")))
    except Exception:
        return None


def report(page_status, *, probe=True, limit=10):
    if sys.platform != "win32" or not background_desktop():
        return dict(ok=False, status="unsupported", error="请在 Windows 独立后台配置中查询，未访问主窗口")
    port = port_number()
    result = dict(ok=True, port=port, desktop_verified=False, logged_in=None, usable=None,
                  tasks=task_snapshot.snapshot(port, limit), timer=None, blockers=[],
                  profile_processes=None)
    page = None
    try:
        owner = win_listener.identity(port)
        if owner:
            if instances.verified_identity(port) != owner:
                raise CDPError("owner changed")
            status = "running"
            if probe:
                page = _page(page_status)
                if page is None:
                    status = "disconnected"
                elif page["loading"]:
                    status = "loading"
                elif page["logged_in"] is False:
                    status = "login_required"
                elif page["dialog"] or page["choices"]:
                    status = "blocked"
                else:
                    status = "ready" if page["usable"] else "not_ready"
        else:
            status = "offline"
            if probe:
                try:
                    counts = _profile_processes(port)
                    result["profile_processes"] = counts
                    if counts["clients"]:
                        status = "no_listener"
                    elif counts["helpers"]:
                        status = "residual_helpers"
                except _CHECK_ERRORS + (KeyError, RecursionError):
                    status = "process_check_failed"
        timer = _timer(port, owner)
        leased = _lease(port)
        if win_listener.identity(port) != owner or (owner and instances.verified_identity(port) != owner):
            return dict(result, status="changed", profile_processes=None)
    except _CHECK_ERRORS:
        return dict(result, status="unverified", profile_processes=None)

    reasons = []
    if owner:
        if leased:
            reasons.append("lease")
        if leased is None:
            reasons.append("check_failed")
        if not result["tasks"]["known"]:
            reasons.append("receipts_unknown")
        elif result["tasks"]["has_unfinished"]:
            reasons.append("pending_tasks")
        if page:
            result.update(logged_in=page["logged_in"], usable=page["usable"])
            reasons.extend(key for key in ("dialog", "choices") if page[key])
        if timer["state"] == "attempted":
            reasons.append("attempted")
    blockers = [dict(code=key, detail=_REASONS[key]) for key in reasons]
    return dict(result, status=status, desktop_verified=bool(owner), timer=timer, blockers=blockers)
