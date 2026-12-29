"""Ordered queues of background job receipts. No scheduler or desktop access."""
import ctypes
import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager

from . import jobs
from .runtime import database, port_number


class QueueError(ValueError):
    """An actionable message free of caller-supplied inputs."""


def _dpapi(data, decrypt=False):
    """Current Windows user only. CRYPTPROTECT_UI_FORBIDDEN also on restore."""
    if os.name != "nt":
        raise QueueError("保存队列输入需要 Windows 当前用户 DPAPI")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    target = Blob()
    try:
        api = ctypes.WinDLL("crypt32", use_last_error=True)
        call = api.CryptUnprotectData if decrypt else api.CryptProtectData
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(target.data, target.size)
        finally:
            ctypes.memset(target.data, 0, target.size)
            free(target.data)
    except (AttributeError, OSError) as exc:
        raise QueueError("当前 Windows 用户的 DPAPI 无法处理队列输入") from exc


@contextmanager
def _store():
    with jobs._store() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS queues (
            id TEXT PRIMARY KEY, port INTEGER NOT NULL, request_id TEXT NOT NULL,
            digest TEXT NOT NULL, count INTEGER NOT NULL, created REAL NOT NULL,
            inputs BLOB, cleared INTEGER NOT NULL DEFAULT 0, UNIQUE(port,request_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_slots (
            queue_id TEXT NOT NULL, port INTEGER NOT NULL, client_key TEXT NOT NULL,
            task_id TEXT, PRIMARY KEY(port,client_key))""")
        # Never infer ownership from a request name: old queues may be user-created.
        db.execute("""CREATE TABLE IF NOT EXISTS queue_summaries (
            parent_id TEXT PRIMARY KEY, child_id TEXT NOT NULL UNIQUE)""")
        db.execute("CREATE INDEX IF NOT EXISTS slots_by_queue ON queue_slots(queue_id)")
        # Bind inside reserve's transaction, before any click. Deleting a job
        # must leave its slot occupied, even if nobody ever read the receipt.
        db.execute("""CREATE TRIGGER IF NOT EXISTS bind_queue_job AFTER INSERT ON jobs
            BEGIN
                UPDATE queue_slots SET task_id=CASE WHEN task_id IS NULL THEN NEW.id
                    ELSE RAISE(ABORT,'queue receipt already bound') END
                WHERE port=NEW.port AND client_key=NEW.client_key;
            END""")
        # The last task may be completed by a different host, via wait/choose/resume.
        # Clear saved inputs in that transaction even if nobody runs the queue again.
        db.execute("""CREATE TRIGGER IF NOT EXISTS clear_finished_queue AFTER UPDATE OF status ON jobs
            WHEN NEW.status IN ('done','failed','cancelled') AND NEW.client_key LIKE 'q:%'
            BEGIN
                UPDATE queues SET inputs=NULL, cleared=1
                WHERE id=(SELECT queue_id FROM queue_slots WHERE port=NEW.port
                          AND client_key=NEW.client_key AND task_id=NEW.id)
                AND NOT EXISTS (
                    SELECT 1 FROM queue_slots s LEFT JOIN jobs j ON s.task_id=j.id
                    WHERE s.queue_id=queues.id AND
                      (j.status IS NULL OR j.status NOT IN ('done','failed','cancelled'))
                );
            END""")
        yield db


def _key(handle, index):
    return "q:%s:%d" % (handle, index)


class Queue:
    def __init__(self, row, tasks, read_inputs=True):
        self.id = row["id"]
        self.request_id = row["request_id"]
        self.count = row["count"]
        self.inputs_saved = row["inputs"] is not None
        self.inputs_error = ""
        self.tasks = tasks
        if read_inputs and tasks is None and self.inputs_saved:
            try:
                data = _dpapi(row["inputs"], decrypt=True)
                if hashlib.sha256(data).hexdigest() != row["digest"]:
                    raise QueueError("队列参数摘要不匹配")
                self.tasks = json.loads(data)
            except ValueError:
                self.inputs_error = "无法恢复队列输入，请使用原 Windows 用户或提供原任务列表"

    def key(self, index):
        if type(index) is not int or not 0 <= index < self.count:
            raise QueueError("队列索引越界")
        return _key(self.id, index)

    def lookup(self, index):
        with database() as db:
            row = db.execute(
                "SELECT s.task_id,j.* FROM queue_slots s LEFT JOIN jobs j "
                "ON j.id=s.task_id AND j.port=s.port WHERE s.port=? AND s.queue_id=? "
                "AND s.client_key=?", (port_number(), self.id, self.key(index))).fetchone()
        if not row:
            raise QueueError("当前实例找不到这个队列")
        if row["task_id"] is None:
            return None
        if row["id"] is None:
            raise QueueError("队列子任务回执已被遗忘，无法自动重发")
        return jobs._read(row)

    def clear_inputs(self):
        with database() as db:
            if not db.execute("UPDATE queues SET inputs=NULL,cleared=1 WHERE port=? AND id=?",
                              (port_number(), self.id)).rowcount:
                raise QueueError("当前实例找不到这个队列")
        self.inputs_saved = False
        self.inputs_error = ""
        self.tasks = None


def open_queue(request_id, tasks=None, save_inputs=False, read_inputs=True, contract=None,
               parent_id=None, existing_only=False):
    if not isinstance(request_id, str) or not request_id.strip():
        raise QueueError("队列需要非空 request_id")
    if type(save_inputs) is not bool:
        raise QueueError("save_inputs 需要布尔值")
    if tasks is not None:
        if not isinstance(tasks, list) or not tasks or not all(isinstance(t, dict) for t in tasks):
            raise QueueError("tasks 需要非空任务列表")
        data = json.dumps(tasks, sort_keys=True, allow_nan=False).encode("utf8")
        # Workflows also pin settings that can trigger additional paid operations.
        # Only their digest is stored. A saved payload belongs to a plain queue.
        if contract is not None:
            if save_inputs:
                raise QueueError("工作流不存储原始输入")
            data += b"\0" + json.dumps(contract, sort_keys=True, allow_nan=False).encode("utf8")
        digest = hashlib.sha256(data).hexdigest()
    port = port_number()
    with _store() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM queues WHERE port=? AND request_id=?",
                         (port, request_id)).fetchone()
        if parent_id is not None:
            if not isinstance(parent_id, str) or request_id != "summary/" + parent_id:
                raise QueueError("汇总请求号与主队列不匹配")
            parent = db.execute(
                "SELECT 1 FROM queues q WHERE q.port=? AND q.id=? AND NOT EXISTS "
                "(SELECT 1 FROM queue_summaries WHERE child_id=q.id)", (port, parent_id)).fetchone()
            if not parent:
                raise QueueError("当前实例找不到对应主队列，无法派发汇总")
            link = db.execute("SELECT child_id FROM queue_summaries WHERE parent_id=?",
                              (parent_id,)).fetchone()
            if (row or link) and not (row and link and row["id"] == link["child_id"]):
                raise QueueError("无法确认现有汇总队列归属，请核对原任务，避免重复派发")
        if not row:
            if tasks is None or existing_only:
                raise QueueError("当前实例找不到这个队列")
            handle = uuid.uuid4().hex
            db.execute("INSERT INTO queues(id,port,request_id,digest,count,created) "
                       "VALUES(?,?,?,?,?,?)", (handle, port, request_id, digest, len(tasks), time.time()))
            if parent_id is not None:
                db.execute("INSERT INTO queue_summaries(parent_id,child_id) VALUES(?,?)",
                           (parent_id, handle))
            db.executemany("INSERT INTO queue_slots(queue_id,port,client_key) VALUES(?,?,?)",
                           ((handle, port, _key(handle, i)) for i in range(len(tasks))))
        elif tasks is not None and row["digest"] != digest:
            raise QueueError("request_id 对应另一份队列参数，请使用新的请求号")
        if save_inputs and tasks is not None and (not row or not row["cleared"]):
            db.execute("UPDATE queues SET inputs=? WHERE port=? AND request_id=?",
                       (_dpapi(data), port, request_id))
        row = db.execute("SELECT * FROM queues WHERE port=? AND request_id=?",
                         (port, request_id)).fetchone()
    return Queue(row, tasks, read_inputs)


def listing(limit=30):
    with _store() as db:
        rows = db.execute(
            "SELECT id AS queue_id,request_id,count,created,inputs IS NOT NULL AS inputs_saved,"
            "(SELECT count(task_id) FROM queue_slots WHERE queue_id=q.id) AS registered "
            "FROM queues q WHERE port=? ORDER BY created DESC,rowid DESC LIMIT ?",
            (port_number(), max(0, int(limit))))
        return dict(ok=True, port=port_number(),
                    queues=[dict(r, inputs_saved=bool(r["inputs_saved"])) for r in rows])


def forget(request_id):
    port = port_number()
    with _store() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT id FROM queues WHERE port=? AND request_id=?",
                         (port, request_id)).fetchone()
        if row:
            handle = row["id"]
            if db.execute("SELECT 1 FROM queue_summaries WHERE child_id=?", (handle,)).fetchone():
                raise QueueError("汇总队列不能单独遗忘，请使用主队列的请求号")
            link = db.execute("SELECT child_id FROM queue_summaries WHERE parent_id=?",
                              (handle,)).fetchone()
            if link:
                db.execute("DELETE FROM queue_summaries WHERE parent_id=?", (handle,))
            for queue_id in ([link["child_id"], handle] if link else [handle]):
                db.execute("DELETE FROM queue_slots WHERE port=? AND queue_id=?", (port, queue_id))
                db.execute("DELETE FROM queues WHERE port=? AND id=?", (port, queue_id))
    return dict(ok=True, forgotten=bool(row), request_id=request_id)
