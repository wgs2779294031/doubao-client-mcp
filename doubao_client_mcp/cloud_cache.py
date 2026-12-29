"""Local resumable cloud chunks. No prompts, paths, or reply text in the cache."""
import contextlib
import hashlib
import json
import math
import sqlite3
import time

from . import runtime


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _database():
    path = runtime.state_dir() / "cloud-cache.sqlite3"
    db = sqlite3.connect(str(path), timeout=2)
    try:
        with db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("""CREATE TABLE IF NOT EXISTS chunks (
                port INTEGER, cid TEXT, version TEXT, part INTEGER,
                digest TEXT, payload BLOB, updated REAL,
                PRIMARY KEY(port, cid, version, part))""")
            yield db
    finally:
        db.close()


def clear_cache(port=None, conversation_id="", older_than_days=0):
    """Delete cached chunks for this port, optionally restricted by conversation and age."""
    days = float(older_than_days)
    if not math.isfinite(days) or days < 0:
        raise ValueError("older_than_days 必须是非负有限数")
    clauses = ["port=?"]
    args = [runtime.port_number(port)]
    if conversation_id:
        clauses.append("cid=?")
        args.append(_digest(conversation_id))
    if days:
        clauses.append("updated<?")
        args.append(time.time() - days * 86400)
    with _database() as db:
        return db.execute("DELETE FROM chunks WHERE " + " AND ".join(clauses), args).rowcount


class ChunkCache:
    """Each write commits independently. Cache failure must not lose a valid download."""

    def __init__(self, port, cid, path, size, sha256, chunk_lines, enabled):
        version = _digest(json.dumps([path, size, sha256, chunk_lines]))
        self.key = (runtime.port_number(port), _digest(cid), version)
        self.enabled = enabled

    def _execute(self, sql, args=()):
        if not self.enabled:
            return None
        try:
            with _database() as db:
                return db.execute(sql, self.key + args).fetchone()
        except (sqlite3.Error, OSError):
            self.enabled = False
            return None

    def load(self, index, expected):
        row = self._execute("SELECT digest,payload FROM chunks WHERE port=? AND cid=? "
                            "AND version=? AND part=? AND length(payload)=?", (index, expected))
        if row and isinstance(row[1], bytes) and hashlib.sha256(row[1]).hexdigest() == row[0]:
            return row[1]
        return None

    def store(self, index, data):
        self._execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?)",
                      (index, hashlib.sha256(data).hexdigest(), data, time.time()))

    def discard(self):
        self._execute("DELETE FROM chunks WHERE port=? AND cid=? AND version=?")
