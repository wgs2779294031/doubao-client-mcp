"""Durable handles for explicit background tasks. No daemon or stored prompts."""
import hashlib
import json
import time
import uuid
from contextlib import contextmanager

from .runtime import database, port_number

FINAL = {"done", "cancelled", "failed"}


@contextmanager
def _store():
    with database() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, port INTEGER NOT NULL, client_key TEXT,
            digest TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
            cid TEXT, status TEXT NOT NULL, context TEXT NOT NULL, result TEXT NOT NULL,
            UNIQUE(port, client_key))""")
        conn.execute("CREATE INDEX IF NOT EXISTS by_conversation ON jobs(port,cid,updated)")
        yield conn


def _read(row):
    return Job(row["id"], row["client_key"], json.loads(row["context"]),
               json.loads(row["result"]), row["updated"])


class Job:
    def __init__(self, handle, key, context, result, updated):
        self._updated = updated
        self.id = handle
        self.key = key
        self.context = context
        self.result = result

    @property
    def cid(self):
        return self.context.get("conversation_id") or self.result.get("conversation_id", "")

    def view(self):
        out = dict(self.result, task_id=self.id, port=port_number(), conversation_id=self.cid)
        if self.key:
            out["request_id"] = self.key
        return out

    def update(self, context, result=None):
        if result is None:
            result = self.result
            if context.get("confirmed") and result["status"] == "dispatching":
                result = dict(ok=True, status="running")
        status = result["status"]
        if status in FINAL:
            context = {k: context[k] for k in ("conversation_id", "question_id", "answer_id")
                       if context.get(k)}
        cid = context.get("conversation_id") or result.get("conversation_id", "")
        # Use the existing timestamp as a revision even on coarse clocks.
        # A stale callback must never resurrect a finished or forgotten job.
        updated = max(time.time(), self._updated + 0.000001)
        with _store() as db:
            changed = db.execute(
                "UPDATE jobs SET updated=?,cid=?,status=?,context=?,result=? "
                "WHERE id=? AND port=? AND updated=? AND status NOT IN ('done','failed','cancelled')",
                (updated, cid, status, json.dumps(context, ensure_ascii=False),
                 json.dumps(result, ensure_ascii=False), self.id, port_number(), self._updated))
            if not changed.rowcount:
                raise RuntimeError("任务状态已变化，请重新读取任务")
        self.context, self.result, self._updated = context, result, updated
        return self.view()


def replay(job):
    """Only after acquiring the window lock and finding an existing request.

    No sender can still own the window. A crash could have interrupted the
    receipt after a click, so never submit again or report a successful send.
    Unlocked cache reads must not perform this transition.
    """
    if job.result["status"] == "dispatching":
        return job.update(job.context, dict(
            ok=False, status="send_unknown",
            hint="上次派发中断，未确认是否发送。请先核对原会话，勿重复发送"))
    return job.view()


def reserve(arguments, request_id=""):
    """Reserve before any input. A repeated key never sends again."""
    digest = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode("utf8")).hexdigest()
    key = request_id or None
    now = time.time()
    job = Job(uuid.uuid4().hex, key, {}, dict(ok=True, status="dispatching"), now)
    with _store() as db:
        inserted = db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (job.id, port_number(), key, digest, now, now, "", "dispatching",
                               "{}", json.dumps(job.result)))
        if inserted.rowcount == 1:
            return job, True
        row = db.execute("SELECT * FROM jobs WHERE port=? AND client_key=?",
                         (port_number(), key)).fetchone()
        if not row or row["digest"] != digest:
            raise ValueError("request_id 对应另一份任务参数，请使用新的请求号")
        return _read(row), False


def has_request(request_id):
    """Check only for a cached key. The caller still verifies the payload in reserve()."""
    with _store() as db:
        return db.execute("SELECT 1 FROM jobs WHERE port=? AND client_key=?",
                          (port_number(), request_id)).fetchone() is not None


def get(task_id):
    with _store() as db:
        row = db.execute("SELECT * FROM jobs WHERE port=? AND id=?",
                         (port_number(), task_id)).fetchone()
    if not row:
        raise ValueError("当前实例找不到这个任务号")
    return _read(row)


def follow_up(original, task_id):
    """A manually supplied continuation must be newer and in the exact same chat."""
    with _store() as db:
        row = db.execute(
            "SELECT j.* FROM jobs j JOIN jobs p ON j.port=p.port AND j.cid=p.cid "
            "WHERE p.port=? AND p.id=? AND j.id=? AND j.id<>p.id AND j.cid<>'' "
            "AND j.created>p.updated AND j.status='done' AND p.status='done'",
            (port_number(), original, task_id)).fetchone()
    return _read(row) if row else None


def active(cid):
    if not cid:
        return None
    with _store() as db:
        row = db.execute("SELECT * FROM jobs WHERE port=? AND cid=? "
                         "AND status NOT IN ('done','cancelled','failed') "
                         "ORDER BY updated DESC LIMIT 1", (port_number(), cid)).fetchone()
        return _read(row) if row else None


def listing(limit=30, status=""):
    with _store() as db:
        rows = db.execute("SELECT id AS task_id,client_key AS request_id,cid AS conversation_id,"
                          "status,created,updated FROM jobs WHERE port=? AND (?='' OR status=?) "
                          "ORDER BY updated DESC LIMIT ?", (port_number(),status,status,max(0,int(limit))))
        return dict(ok=True, port=port_number(), tasks=[dict(r) for r in rows])


def has_unfinished():
    """Protect active and ambiguous deliveries when closing a dedicated client."""
    with _store() as db:
        port = port_number()
        return bool(db.execute("SELECT 1 FROM turns WHERE port=? LIMIT 1", (port,)).fetchone()
                    or db.execute("SELECT 1 FROM jobs WHERE port=? AND status NOT IN "
                                  "('done','cancelled','failed') LIMIT 1", (port,)).fetchone())


def forget(task_id):
    """Delete one local record only. No action on the Doubao account."""
    with _store() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT cid FROM jobs WHERE port=? AND id=?",
                         (port_number(),task_id)).fetchone()
        if row and row["cid"]:
            pending = db.execute("SELECT context FROM turns WHERE port=? AND cid=?",
                                 (port_number(),row["cid"])).fetchone()
            if pending and json.loads(pending[0]).get("task_id") == task_id:
                db.execute("DELETE FROM turns WHERE port=? AND cid=?", (port_number(),row["cid"]))
        db.execute("DELETE FROM jobs WHERE port=? AND id=?", (port_number(),task_id))
    return dict(ok=True, forgotten=bool(row), task_id=task_id)
