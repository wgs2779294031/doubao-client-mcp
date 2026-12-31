"""Collect only the requested outputs, under the same window lock as the original jobs."""
import uuid

from . import deliveries, jobs, queueing, turn
from .cdp_client import CancelledError
from .cloud_fetch import CloudFetchError
from .runtime import database, port_number


def _slot(qid, number, task, *, expected=0, claim=None):
    """Keep prior media counts and single-use cloud retry IDs across processes."""
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS workflow_downloads (queue_id TEXT, slot INTEGER, "
                   "expected INTEGER, attempt TEXT, PRIMARY KEY(queue_id,slot))")
        db.execute("""CREATE TRIGGER IF NOT EXISTS forget_downloads AFTER DELETE ON queues
            BEGIN DELETE FROM workflow_downloads WHERE queue_id=OLD.id; END""")
        db.execute("BEGIN IMMEDIATE")
        linked = db.execute("SELECT 1 FROM queue_slots s JOIN queues q ON q.id=s.queue_id AND q.port=s.port "
                            "WHERE q.port=? AND q.id=? AND s.task_id=?", (port_number(), qid, task)).fetchone()
        if not linked:
            raise deliveries.DeliveryError("原队列与任务不再关联，未执行下载")
        db.execute("INSERT OR IGNORE INTO workflow_downloads VALUES(?,?,?, '')", (qid, number, expected))
        if expected:
            db.execute("UPDATE workflow_downloads SET expected=max(expected,?) WHERE queue_id=? AND slot=?",
                       (expected, qid, number))
        if claim is not None:
            changed = db.execute("UPDATE workflow_downloads SET attempt=? WHERE queue_id=? AND slot=? AND attempt=?",
                                 (uuid.uuid4().hex, qid, number, claim))
            if not changed.rowcount:
                raise CloudFetchError("取回状态已变化，请核对原会话", reason="check_download")
        return db.execute("SELECT expected,attempt FROM workflow_downloads WHERE queue_id=? AND slot=?",
                          (qid, number)).fetchone()


def _retrieve(item, kind, number, qid, args, budget, cancel, api, follow_up=None):
    folder = deliveries.folder(args["dest"], kind, qid, number)
    original = item["task_id"]
    if follow_up:
        item = follow_up.view()
    task = item["task_id"]

    def cached():
        files = deliveries.load(folder, task)
        if files:
            return dict(ok=True, status="done", artifacts=files, reused=True)

    prior = cached()
    if prior:
        return prior
    runner = queueing.Runner(api, budget(), cancel)
    with api._window(port_number(), runner._waiting) as bind:
        # Another process can finish the same download while this caller waits.
        prior = cached()
        if prior:
            return prior
        job = jobs.get(task)
        if (job.result["status"] != "done" or not job.cid
                or job.cid != item.get("conversation_id") or not item.get("answer_id")
                or job.context.get("answer_id") != item["answer_id"]):
            raise deliveries.DeliveryError("无法核对任务、会话与回答，未取回文件")
        if not budget():
            return dict(ok=True, status="pending")
        if kind == "cloud":
            attempt = _slot(qid, number, task)["attempt"]
            if attempt and attempt != args.get("retry_download"):
                return dict(ok=False, status="check_download", retry_id=attempt,
                            hint="请先检查本地目录与云端会话。确认需要重试后，将本次 retry_id 传给 retry_download")
        ready = runner._ready(False, bind)
        if ready:
            return ready
        remaining = budget()
        if not remaining:
            return dict(ok=True, status="pending")
        cap = args.get("max_bytes")
        if kind == "cloud":
            # Only consume an attempt immediately before the first follow-up.
            # A pre-existing dialog or unfinished turn must not consume it.
            result = api.tool_doubao_cloud_get(
                conversation_id=job.cid, path=args["paths"][number-1], dest=str(folder),
                timeout=min(remaining, 240), max_bytes=cap, cancel=cancel, reserve_manifest=True,
                budget=budget, before_send=lambda: _slot(qid, number, task, claim=attempt))
            if not result.get("ok") or result.get("status") != "done":
                return dict(result, ok=False)
            if not result.get("verified") or result.get("conversation_id") != job.cid:
                return dict(result, ok=False, status="unverified")
            files = result
        else:
            seen = sum(m.get("kind") == kind for m in item.get("media") or [])
            def count(n):
                return _slot(qid, number, original, expected=max(n, seen))["expected"]

            data = dict(task_id=task, dest=str(folder), kind=kind, _reuse=True, _on_count=count)
            if cap:
                data["max_bytes"] = cap
            result = api._message_output(data, cancel, save=True)
            if not result.get("ok"):
                if (job.result.get("answer", "").strip() and not seen
                        and any(f.get("reason") == "media_not_visible" for f in result.get("failures", []))):
                    if turn.generation_notice(job.result["answer"]):
                        return dict(result, ok=True, status="pending", hint="生成仍在排队，稍后带原参数复查")
                    return dict(result, status="needs_review",
                                hint="目前只有文字，请检查回复。需要澄清时在原会话提问，完成后用 follow_ups 指定后续任务号")
                return result
            files = result.get("artifacts")
        return dict(ok=True, status="done", reused=False,
                    artifacts=deliveries.commit(folder, task, files))


def collect(result, args, budget, cancel, api):
    cloud = result["workflow"] == "cloud"
    replacements = {}
    for entry in args.get("follow_ups", []):
        number = entry["index"]
        original = result["results"][number-1]
        later = jobs.follow_up(original.get("task_id"), entry["task_id"])
        if (not later or not later.context.get("answer_id") or later.cid != original.get("conversation_id")
                or later.context["answer_id"] == original.get("answer_id")):
            raise api._InputError("请选择原会话中随后完成的不同任务，核对任务号和批次序号")
        replacements[number] = later
    work = (["cloud"] * len(args["paths"]) if cloud
            else [item["kind"] for item in args["items"]])
    downloads = []
    for number, kind in enumerate(work, 1):
        if not budget():
            break
        item = result["results"][0 if cloud else number - 1]
        if item["status"] != "done":
            downloads.append(dict(index=number, kind=kind, status="skipped", ok=False))
            continue
        try:
            data = _retrieve(item, kind, number, result["queue_id"], args, budget, cancel, api,
                             replacements.get(number))
        except queueing._Expired:
            data = dict(ok=True, status="pending")
        except CancelledError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            data = dict(ok=False, status="error", error=api._error_text(exc))
        if number in replacements:
            data["follow_up_task_id"] = replacements[number].id
        downloads.append(dict(data, index=number, kind=kind))
        if data.get("status") != "done" and (cloud or not args.get("continue_on_error")
                or data.get("status") in ("pending", "blocked", "awaiting_choice", "send_unknown")):
            break
    complete = sum(d.get("status") == "done" and bool(d.get("ok")) for d in downloads)
    result.update(downloads=downloads, downloaded=complete, downloads_remaining=len(work)-complete,
                  artifacts=[f for item in downloads for f in item.get("artifacts", [])])
    if complete != len(work):
        failed = [d for d in downloads if not d.get("ok")]
        state = "partial" if failed else "pending"
        if failed and failed[-1].get("status") in (
                "check_download", "send_unknown", "blocked", "awaiting_choice", "running", "timeout", "needs_review"):
            state = failed[-1]["status"]
        result.update(ok=not failed, status=state, next_stage="download")
        if state == "check_download" and failed[-1].get("retry_id"):
            result.update(retry_id=failed[-1]["retry_id"], hint=failed[-1]["hint"])
    return result
