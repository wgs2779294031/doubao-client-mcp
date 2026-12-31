"""Read local receipts without opening a desktop or initializing a state store."""
from contextlib import closing, contextmanager
import os
import re
import sqlite3

from . import runtime


@contextmanager
def read_database():
    """One consistent read. Only a missing database is a known empty store."""
    path = runtime.state_dir(create=False) / "turns.sqlite3"
    try:
        if os.name == "nt":
            # This client uses rollback journals. Even mode=ro can create WAL
            # sidecars. Avoid opening a second file handle on POSIX (fcntl locks).
            with path.open("rb") as stream:
                if stream.read(20)[18:] != b"\x01\x01":
                    raise sqlite3.DatabaseError("unsupported database header")
        else:
            path.stat()
    except FileNotFoundError:
        # Windows also reports PATH_NOT_FOUND when an ancestor is a file.
        for parent in path.parents:
            if parent.exists():
                if not parent.is_dir():
                    raise NotADirectoryError
                break
        else:
            raise
        yield None
        return
    # Keep SQLite locking enabled. An immutable connection could read stale pages.
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def _queues(db, port, limit, out):
    # A forgotten receipt leaves its slot permanently occupied. Never classify
    # that slot as an unsent item, or count a bound job a second time.
    rows = db.execute("""
        SELECT q.count AS total, count(s.queue_id) AS slots, count(s.task_id) AS registered,
               count(j.id) AS matched,
               sum(CASE WHEN j.status IN ('done','failed','cancelled') THEN 1 ELSE 0 END) AS finished
        FROM queues q LEFT JOIN queue_slots s ON s.queue_id=q.id AND s.port=q.port
        LEFT JOIN jobs j ON j.id=s.task_id AND j.port=s.port
        WHERE q.port=? GROUP BY q.id ORDER BY q.created DESC,q.rowid DESC""", (port,))
    for total, slots, registered, matched, finished in rows:
        if total != slots or not slots:
            raise ValueError("inconsistent queue")
        if finished == total:
            continue
        queued, missing = slots - registered, registered - matched
        out["unfinished"] += 1
        out["queued"] += queued
        out["missing"] += missing
        if len(out["items"]) < limit:
            out["items"].append(dict(total=slots, finished=finished, queued=queued, missing=missing))


def _receipts(db, port, limit, out):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    turns = "SELECT count(*) FROM turns t WHERE t.port=?"
    if "jobs" in tables:
        # A pending job already accounts for the recovery row of the same chat.
        turns += """ AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.port=t.port AND j.cid=t.cid
                     AND j.status NOT IN ('done','failed','cancelled'))"""
        rows = db.execute("SELECT id,status FROM jobs WHERE port=? "
                          "AND status NOT IN ('done','failed','cancelled') "
                          "ORDER BY updated DESC,rowid DESC", (port,))
        for handle, status in rows:
            if status == "running":
                out["running"] += 1
            elif status in ("awaiting_choice", "blocked"):
                out["waiting"] += 1
            else:
                out["uncertain"] += 1
                if status not in ("dispatching", "send_unknown"):
                    status = "unknown"
            if not isinstance(handle, str) or not re.fullmatch("[0-9a-f]{32}", handle):
                raise ValueError("invalid receipt")
            if len(out["tasks"]) < limit:
                out["tasks"].append(dict(task_id=handle, status=status))
    out["pending_turns"] = db.execute(turns, (port,)).fetchone()[0]
    if tables.intersection(("queues", "queue_slots")):
        _queues(db, port, limit, out["queues"])


def snapshot(port, limit=10):
    """Nonterminal local receipts only. No claim about live generation or delivery."""
    out = dict(known=True, source="local_receipts", running=0, waiting=0, uncertain=0,
               pending_turns=0, tasks=[], queues=dict(unfinished=0, queued=0, missing=0, items=[]))
    try:
        with read_database() as db:
            if db is not None:
                _receipts(db, runtime.port_number(port), limit, out)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return dict(known=False, source="local_receipts")
    out["uncollected"] = out["running"] + out["waiting"] + out["uncertain"] + out["pending_turns"]
    out["has_unfinished"] = out["uncollected"] > 0
    return out
