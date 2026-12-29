"""Optional idle release for a verified, inactive Windows desktop."""
from contextlib import contextmanager
import sqlite3
import sys
import threading
from time import monotonic

from . import instances, lifecycle, win_listener
from .cdp_client import CDPError, CancelledError
from .config import background_desktop, port_number
from .runtime import database, state_dir, window_lock


def _port(seconds):
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("空闲秒数必须为正整数")
    if sys.platform != "win32" or not background_desktop():
        raise CDPError("空闲退出仅用于 Windows 独立后台桌面")
    return port_number()  # rejects 9222 in background mode


@contextmanager
def _activity():
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS idle_activity (port INTEGER PRIMARY KEY, "
                   "pid INTEGER, created INTEGER, stamp REAL, attempted INTEGER)")
        yield db


def _reset(db, port, identity, now):
    db.execute("INSERT OR REPLACE INTO idle_activity VALUES (?,?,?,?,0)", (port, *identity, now))


def _invalid(port):
    # A temporary SQLite failure must not revive an old timer in another host.
    return state_dir() / ("idle-%d.invalid" % port)


def record_activity(port=None):
    """Best effort, called under the caller's window_lock even on an interrupted turn."""
    configured = None
    try:
        if sys.platform != "win32" or not background_desktop():
            return False
        configured = port_number()
        if port is not None and port != configured:
            return False
        with _activity() as db:
            try:
                identity = instances.verified_identity(configured)
            except (CDPError, OSError, ValueError):
                # Don't inherit a stale timeout after a transient verification failure.
                db.execute("DELETE FROM idle_activity WHERE port=?", (configured,))
                return False
            _reset(db, configured, identity, monotonic())
        return True
    except (RuntimeError, ValueError, OSError, sqlite3.Error):
        if configured is not None:
            try:
                _invalid(configured).touch()
            except (OSError, RuntimeError, ValueError):
                pass
        return False


def release_if_idle(seconds, cancel=None):
    """Check only the configured client. Never launch, force quit or retry an uncertain exit."""
    port = _port(seconds)

    def result(status):
        return dict(ok=True, port=port, stopped=status == "stopped", status=status)

    with window_lock(port, cancel):
        owner = win_listener.identity(port)
        if owner is None:
            return result("absent")
        if instances.verified_identity(port) != owner:
            raise CDPError("后台实例已变化，未退出")
        # On Windows monotonic time is shared across processes. Creation time pins
        # each row to one process lifetime, including across OS restarts.
        now = monotonic()
        invalid = _invalid(port)
        if invalid.exists():
            with _activity() as db:
                _reset(db, port, owner, now)
            invalid.unlink()
            return result("tracking")
        with _activity() as db:
            row = db.execute("SELECT stamp,attempted FROM idle_activity WHERE port=? "
                             "AND pid=? AND created=?", (port, *owner)).fetchone()
            if not row or row["stamp"] > now:
                _reset(db, port, owner, now)
                return result("tracking")
            if row["attempted"]:
                return result("attempted")
            if now - row["stamp"] < seconds:
                return result("active")

        instances.check_update_safe(*instances._target(port, True, None))
        if instances.verified_identity(port) != owner:
            raise CDPError("空闲检查期间后台实例已变化，未退出")
        if cancel and cancel():
            raise CancelledError("空闲退出检查已取消")
        # Commit before requesting shutdown. Even if the host disappears or a
        # dialog blocks exit, other watchers must wait for new activity.
        with _activity() as db:
            claim = db.execute("UPDATE idle_activity SET attempted=1 WHERE port=? AND pid=? "
                               "AND created=? AND stamp=? AND attempted=0", (port, *owner, row["stamp"]))
            if claim.rowcount != 1:
                raise CDPError("空闲记录已变化，未退出")
        if cancel and cancel():
            raise CancelledError("空闲退出检查已取消")
        lifecycle._close(port, owner)
        return result("stopped")


@contextmanager
def watch(seconds=None):
    """Only run while the opt-in stdio host is alive. Never hold up host teardown."""
    if seconds is None or seconds == 0:
        yield
        return
    _port(seconds)
    stop = threading.Event()

    def run():
        while not stop.wait(min(seconds, 30)):
            try:
                release_if_idle(seconds, stop.is_set)
            except (RuntimeError, ValueError, OSError, sqlite3.Error):
                # A busy, unverified or updating client must stay open.
                continue

    worker = threading.Thread(target=run, name="doubao-idle", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=0.5)
