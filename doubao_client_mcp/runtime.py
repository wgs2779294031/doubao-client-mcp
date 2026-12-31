"""Per-desktop coordination. Only incomplete turns need a local recovery record."""
import contextlib
import errno
import json
import os
from pathlib import Path
import sqlite3
import time

from .cdp_client import CancelledError
from .config import background_desktop, port_number, requires_verification


def config_root(*, create=True):
    custom = os.getenv("DOUBAO_MCP_STATE_DIR")
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "state")
    path = Path(custom).expanduser().resolve() if custom else base / "doubao-client-mcp"
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def state_dir(*, create=True):
    # Do not reuse foreground jobs, ids, or cached files in an isolated mode.
    root = config_root(create=create)
    if not requires_verification():
        return root
    path = root / ("background" if background_desktop() else "isolated")
    if create:
        path.mkdir(exist_ok=True, mode=0o700)
    return path


@contextlib.contextmanager
def database():
    db = sqlite3.connect(str(state_dir() / "turns.sqlite3"), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("CREATE TABLE IF NOT EXISTS turns (port INTEGER, cid TEXT, "
                       "updated REAL, context TEXT, PRIMARY KEY(port,cid))")
            yield db
    finally:
        db.close()


def load_turn(cid):
    if not cid:
        return {}
    with database() as db:
        row = db.execute("SELECT context FROM turns WHERE port=? AND cid=?",
                         (port_number(), cid)).fetchone()
        return json.loads(row[0]) if row else {}


def save_turn(context, done=False):
    cid = context.get("conversation_id")
    if not cid:
        return
    with database() as db:
        if done:
            db.execute("DELETE FROM turns WHERE port=? AND cid=?", (port_number(), cid))
        else:
            db.execute("INSERT OR REPLACE INTO turns VALUES(?,?,?,?)",
                       (port_number(), cid, time.time(), json.dumps(context, ensure_ascii=False)))


@contextlib.contextmanager
def window_lock(port, cancel=None):
    """One desktop, one writer across MCP hosts and command-line calls.

    Use an OS lock released on process exit. Never unlink a live lock file.
    Separate state directories still coordinate the same desktop.
    """
    root = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
    if os.getenv("DOUBAO_MCP_LOCK_DIR"):
        root = Path(os.environ["DOUBAO_MCP_LOCK_DIR"])
    path = root / "doubao-client-mcp" / ("window-%d.lock" % port_number(port))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            # Windows can lock a range beyond EOF. Never write byte zero
            # before locking: another process may already own that range.
            handle.seek(0)
            def acquire():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            if cancel and cancel():
                raise CancelledError("排队时请求已取消")
            try:
                acquire()
                break
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                time.sleep(0.1)
        if os.name == "nt" and not os.fstat(handle.fileno()).st_size:
            # Keep compatibility with clients expecting a one-byte file.
            handle.write(b"\0")
            handle.flush()
        yield
