"""Optional local request counts. No per-call records or cost/token estimates."""
import contextlib
import datetime
import math
import os
import re
import sqlite3
import threading

from . import runtime


_LOCK = threading.Lock()
_TOOL = re.compile(r"doubao_[a-z0-9_]{1,64}")
_MODEL = re.compile(r"[a-zA-Z0-9\u3400-\u9fff][a-zA-Z0-9\u3400-\u9fff ._+()（）-]{0,63}")
_PENDING = {"running", "dispatching", "submitted", "awaiting_choice", "blocked", "pending"}
_SUCCESS = {"done", "ok", "success", "completed"}
_BUCKETS = ("success", "running", "failed", "cancelled")


def enabled():
    return os.getenv("DOUBAO_MCP_USAGE", "1").strip().lower() not in {"0", "false", "no", "off"}


def _today():
    return datetime.date.today()


def _model_label(model):
    # The optional requested model is a label, never a free-form error or path.
    if not isinstance(model, str):
        return ""
    label = model.strip(" ")
    if not _MODEL.fullmatch(label) or label.isdecimal() or re.search(r"\d{12,}", label):
        return ""
    return label


@contextlib.contextmanager
def _db(*, recording=False):
    # A counter is written after the reply, outside the window lock. Allow
    # the same busy timeout as the task database while competing hosts commit.
    # Keep the short timeout for interactive reports and explicit clears.
    with _LOCK:
        db = sqlite3.connect(str(runtime.state_dir() / "usage.sqlite3"), timeout=10 if recording else 3)
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS usage (
                    day TEXT, tool TEXT, model TEXT, bucket TEXT,
                    requests INTEGER, elapsed_ms INTEGER,
                    PRIMARY KEY(day, tool, model, bucket))""")
                yield db
        finally:
            db.close()


def record(tool, status, seconds, model=""):
    """Count one MCP call by its returned state; returns False when unavailable."""
    if (not enabled() or not isinstance(tool, str) or not _TOOL.fullmatch(tool)
            or tool in {"doubao_usage", "doubao_background_status"}):
        return False
    try:
        duration = float(seconds)
        if duration < 0 or not math.isfinite(duration):
            return False
        bucket = ("success" if status in _SUCCESS else "running" if status in _PENDING
                  else "cancelled" if status == "cancelled" else "failed")
        row = (_today().isoformat(), tool, _model_label(model), bucket, round(duration * 1000))
        with _db(recording=True) as db:
            db.execute("""INSERT INTO usage VALUES(?,?,?,?,1,?)
                ON CONFLICT(day,tool,model,bucket) DO UPDATE SET
                requests=requests+1, elapsed_ms=elapsed_ms+excluded.elapsed_ms""", row)
        return True
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, RuntimeError):
        return False


def _empty():
    return dict(requests=0, success=0, running=0, failed=0, cancelled=0, elapsed_ms=0)


def _finish(stats):
    elapsed = stats.pop("elapsed_ms")
    stats["seconds"] = elapsed / 1000
    stats["avg_seconds"] = round(stats["seconds"] / stats["requests"], 3) if stats["requests"] else 0
    return stats


def report(days=7, clear=False):
    """Today plus the preceding local calendar days. Explicit clear removes all dates."""
    active = enabled()
    if type(clear) is not bool or type(days) is not int or not 1 <= days <= 3660:
        return dict(ok=False, status="invalid_arguments", error="days 应为 1 至 3660 的整数，clear 应为布尔值")
    today = _today()
    first = today - datetime.timedelta(days=days - 1)
    try:
        with _db() as db:
            if clear:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                cleared = db.execute("SELECT COALESCE(SUM(requests),0) FROM usage").fetchone()[0]
                db.execute("DELETE FROM usage")
                return dict(ok=True, enabled=active, cleared_requests=cleared, scope="all_dates")
            rows = db.execute("SELECT day,tool,model,bucket,requests,elapsed_ms FROM usage "
                              "WHERE day BETWEEN ? AND ?", (first.isoformat(), today.isoformat())).fetchall()
        total = _empty()
        groups = {"day": {}, "tool": {}, "model": {}}
        for day, tool, model, bucket, count, elapsed in rows:
            if bucket not in _BUCKETS:
                raise ValueError("invalid counter")
            targets = [total]
            for key, value in (("day", day), ("tool", tool), ("model", model)):
                targets.append(groups[key].setdefault(value, _empty()))
            for item in targets:
                item["requests"] += count
                item[bucket] += count
                item["elapsed_ms"] += elapsed
        out = dict(ok=True, enabled=active, days=days, start_date=first.isoformat(),
                   end_date=today.isoformat(), totals=_finish(total),
                   note="按本地日期统计 MCP 请求返回时的状态。模型为请求参数，空值表示未指定。"
                        "耗时为请求经过的秒数，不代表费用或 token 用量。")
        for key, group in groups.items():
            out["by_" + key] = [{key: value, **_finish(stats)} for value, stats in sorted(group.items())]
        return out
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, RuntimeError):
        return dict(ok=False, status="usage_unavailable", enabled=active, error="本地统计库不可用")
