"""Optional idle release for a verified, inactive Windows desktop."""
from contextlib import ExitStack, contextmanager
import sqlite3
import sys
import tempfile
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


@contextmanager
def lease(cancel=None):
    """Protect gaps between window operations in a queue or workflow.

    Enter outside window_lock. Registration takes that lock to serialize with
    shutdown, then releases it so other tools and cancellation can proceed.
    Windows deletes the empty file even on abrupt process exit.
    """
    if sys.platform != "win32" or not background_desktop():
        yield
        return
    port = port_number()
    with ExitStack() as stack:
        with window_lock(port, cancel):
            stack.enter_context(tempfile.NamedTemporaryFile(
                dir=str(state_dir()), prefix="idle-%d-" % port, suffix=".lease"))
        yield


def _leased(port):
    prefix = "idle-%d-" % port
    return any(p.name.startswith(prefix) and p.name.endswith(".lease") for p in state_dir().iterdir())


def record_activity(port=None, *, expected_owner=None):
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
                db.execute("DELETE FROM idle_activity WHERE port=? AND attempted=0", (configured,))
                return False
            if expected_owner is not None and identity != expected_owner:
                return False  # The replacement client did not perform this operation.
            _reset(db, configured, identity, monotonic())
        return True
    except (RuntimeError, ValueError, OSError, sqlite3.Error):
        if configured is not None:
            try:
                _invalid(configured).touch()
            except (OSError, RuntimeError, ValueError):
                pass
        return False


def _timer(port, owner, seconds):
    # Windows shares monotonic time across processes. Pin it to one process
    # lifetime. An invalidated timer must not re-arm an uncertain shutdown.
    now = monotonic()
    invalid = _invalid(port)
    with _activity() as db:
        row = db.execute("SELECT stamp,attempted FROM idle_activity WHERE port=? "
                         "AND pid=? AND created=?", (port, *owner)).fetchone()
        if row and row["attempted"]:
            return "attempted", None
        if row and row["stamp"] <= now and not invalid.exists():
            if now - row["stamp"] < seconds:
                return "active", None
            return None, row["stamp"]
        _reset(db, port, owner, now)
    invalid.unlink(missing_ok=True)
    return "tracking", None


def release_if_idle(seconds, cancel=None, *, expected_owner=None):
    """Check only the configured client. Never launch, force quit or retry an uncertain exit."""
    port = _port(seconds)
    if expected_owner is not None and (
            not isinstance(expected_owner, tuple) or len(expected_owner) != 2
            or any(type(i) is not int or i <= 0 for i in expected_owner)):
        raise ValueError("缺少有效的进程 ID 和创建时间")

    def result(status):
        return dict(ok=True, port=port, stopped=status == "stopped", status=status)

    def check_cancel():
        if cancel and cancel():
            raise CancelledError("空闲退出检查已取消")

    check_cancel()
    with window_lock(port, cancel):
        check_cancel()
        owner = win_listener.identity(port)
        if owner is None:
            return result("absent")
        if expected_owner is not None and expected_owner != owner:
            return result("detached")
        if _leased(port):
            return dict(result("in_use"), reason="lease")
        claimed = False

        def before_request():
            # Runs on the desktop worker after every refusal point. Open a new
            # connection on this thread. The cancel callback can also access
            # SQLite, so invoke it outside the write transaction.
            nonlocal claimed
            check_cancel()
            key = (port, *owner, stamp)
            with _activity() as db:
                claim = db.execute("UPDATE idle_activity SET attempted=1 WHERE port=? AND pid=? "
                                   "AND created=? AND stamp=? AND attempted=0", key)
                if claim.rowcount != 1:
                    raise CDPError("空闲记录已变化，未退出")
            # A durable SQLite commit can block. A cancellation or replacement
            # during that wait is still a known non-request, under window_lock.
            try:
                if win_listener.identity(port) != owner:
                    raise lifecycle.OwnerChanged("退出前客户端已变化，未退出")
                check_cancel()
            except BaseException:
                with _activity() as db:
                    db.execute("UPDATE idle_activity SET attempted=0 WHERE port=? AND pid=? "
                               "AND created=? AND stamp=? AND attempted=1", key)
                raise
            claimed = True

        reason = "check_failed"
        try:
            if instances.verified_identity(port) != owner:
                raise lifecycle.OwnerChanged("后台实例已变化，未退出")
            status, stamp = _timer(port, owner, seconds)
            if status:
                return result(status)
            check_cancel()
            target = instances._target(port, True, None)
            # Includes both pending updates and an inconclusive update check.
            reason = "update"
            instances.check_update_safe(*target)
            reason = "check_failed"
            check_cancel()
            if instances.verified_identity(port) != owner:
                raise lifecycle.OwnerChanged("空闲检查期间后台实例已变化，未退出")
            check_cancel()
            lifecycle._close(port, owner, before_request=before_request)
        except CancelledError:
            raise
        except (CDPError, OSError) as exc:
            if claimed:
                raise  # The request may have been sent. Do not retry.
            if expected_owner is not None:
                current = win_listener.identity(port)
                if current is None:
                    return result("absent")
                if current != owner or isinstance(exc, lifecycle.OwnerChanged):
                    return result("detached")
            if isinstance(exc, (lifecycle.OwnerChanged, OSError)):
                raise
            if isinstance(exc, lifecycle.ExitBlocked):
                reason = exc.reason
            return dict(result("busy"), ok=False, error=str(exc), reason=reason)
        if not claimed:
            raise CDPError("未确认发出退出请求，请检查专用客户端")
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
