"""Resumable queues. One live window operation per lock, no daemon or automatic resends."""
import math
import time

from . import instances, jobs, managed, queue_store, win_listener
from .cdp_client import CancelledError
from .config import background_desktop, port_number
from .runtime import window_lock


class _Expired(Exception):
    pass


class Runner:
    """The server adapter supplies the same locked handlers used for individual tools."""

    def __init__(self, api, timeout, cancel, deadline=None):
        self.api, self.cancel = api, cancel
        self.deadline = time.monotonic() + timeout if deadline is None else deadline

    def budget(self):
        if self.cancel and self.cancel():
            raise CancelledError("已中断调度，可用原请求号核对已派发的任务")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _Expired()
        return math.ceil(left)

    def _waiting(self):
        self.budget()
        return False

    def _ready(self, check, bind=None):
        if not background_desktop():
            return None  # A foreground profile may be connected manually, never auto-launch it.
        port = port_number()
        previous = win_listener.identity(port) if not check or bind is not None else None
        if not check and previous is not None:
            if bind is not None:
                bind(previous, previous[0])
            else:
                instances.verified_identity(port)
            return None
        wait = managed.COLD_READY_SECONDS if bind is not None and previous is None else 60
        r = self.api.tool_doubao_launch(port, True, self.cancel, min(wait, self.budget()))
        if not r.get("ok") or not r.get("usable") or not r.get("desktop_verified"):
            managed.track_slow_start(bind, previous, r, port)
            return dict(ok=False, status=r.get("status", "unavailable"),
                        error=r.get("error") or "后台客户端尚未就绪")
        if bind is not None:
            bind(previous, r.get("pid"))
        self.budget()
        return None

    def drive(self, lookup, dispatch=None):
        """Replay only reads. Re-check the queue slot under the same lock as dispatch."""
        retry = False
        while True:
            job = lookup()
            if job and job.result["status"] in jobs.FINAL | {"send_unknown", "awaiting_choice"}:
                return job.view()
            if job is None and dispatch is None:
                return None
            try:
                self.budget()
                with self.api._window(port_number(), self._waiting) as bind:
                    job = lookup()
                    if job:
                        state = job.result["status"]
                        if state == "dispatching":
                            return jobs.replay(job)
                        if state in jobs.FINAL or state in ("send_unknown", "awaiting_choice"):
                            return job.view()
                        if not job.cid or not job.context.get("confirmed"):
                            return dict(job.view(), ok=False, status="unconfirmed",
                                        hint="用 doubao_task 的 recover 指定原会话核对，勿重发")
                    elif dispatch is None:
                        return None
                    unavailable = self._ready(retry or job is None, bind)
                    if unavailable:
                        return dict(unavailable, task_id=job.id if job else None)
                    if not job:
                        self.budget()
                        result = dispatch()
                        if not result.get("task_id"):
                            return dict(result, ok=False, status="error")
                    else:
                        result = self.api.tool_doubao_task(
                            job.id, "refresh", min(15, self.budget()), self.cancel)
                # Only a confirmed, still-pending read can retry. Never retry a click.
                if (job and result.get("status") == "error" and not retry
                        and background_desktop()):
                    retry = True
                    continue
                retry = False
                if result.get("status") != "running":
                    return result
            except _Expired:
                job = lookup()
                if job:
                    return dict(job.view(), time_budget_exhausted=True)
                return None


def resume(args, cancel, api):
    runner = Runner(api, args.get("timeout", 300), cancel)
    return runner.drive(lambda: jobs.get(args["task_id"]))


def run(args, cancel, api, contract=None, parent_id=None, replay_only=False, *, deadline=None,
        verify_models=None, allow_fast_fallback=False):
    action = args.get("action", "run")
    if action == "list":
        return queue_store.listing(args.get("limit", 30))
    key = args.get("request_id", "")
    if not key.strip():
        raise api._InputError("队列需要非空 request_id")
    if action == "forget":
        with window_lock(port_number(), cancel):
            return queue_store.forget(key)
    if action == "stage" and not args.get("tasks"):
        raise api._InputError("登记队列需要 tasks")
    if action == "get" and ("tasks" in args or "save_inputs" in args):
        raise api._InputError("只读查询请只提供 request_id")
    if args.get("save_inputs") and "tasks" not in args:
        raise api._InputError("保存输入需要提供 tasks")
    q = queue_store.open_queue(key, args.get("tasks"), args.get("save_inputs", False),
                               read_inputs=action == "run", contract=contract, parent_id=parent_id,
                               existing_only=replay_only)
    if q.tasks is not None:
        # Validate restored plans too. Never dispatch an old or malformed plan piecemeal.
        api._validate_args("doubao_queue", dict(tasks=q.tasks))
    runner = Runner(api, args.get("timeout", 300), cancel, deadline)
    results = []
    state = "staged"
    more = action == "run" and not replay_only
    hint = ""
    for i in range(q.count):
        def lookup():
            return q.lookup(i)

        def send():
            params = dict(q.tasks[i], request_id=q.key(i), background=True)
            # Private dispatch options, derived only from validated smart plans.
            # Terminal queue replays must not visit the desktop to check a menu.
            if i == 0 and verify_models:
                params["verify_models"] = verify_models
            if allow_fast_fallback:
                params["allow_fast_fallback"] = True
            return api.DISPATCH["doubao_ask"](params, cancel)

        if cancel and cancel():
            raise CancelledError("调度已取消，可用原请求号查询进度")
        if more:
            api._progress({"phase": "处理队列第 %d/%d 项" % (i + 1, q.count)})
            item = runner.drive(lookup, send if q.tasks else None)
            if not item:
                more = False
                if q.tasks is None:
                    state = "inputs_required"
                    hint = q.inputs_error or "请带原 tasks 和相同 request_id 继续，已发出的项不会重发"
                else:
                    state = "pending"
                    hint = "本次调度时间已用完，用原请求号继续"
            else:
                state = item["status"]
                more = state == "done" or (state in jobs.FINAL and args.get("continue_on_error"))
        else:
            job = lookup()
            item = job.view() if job else None
        results.append(dict(item or {"status": "queued"}, index=i))

    done = sum(r["status"] == "done" for r in results)
    finished = sum(r["status"] in jobs.FINAL for r in results)
    if finished == q.count:
        state = "done" if done == q.count else "partial"
        if action == "run" and q.inputs_saved:
            q.clear_inputs()
    elif action != "run" or replay_only:
        state = next((r["status"] for r in results if r["status"] not in ("done", "queued")),
                     "pending" if finished else state)
    out = dict(ok=state in ("done", "staged", "pending", "running", "awaiting_choice", "dispatching"),
               status=state, queue_id=q.id, request_id=key, inputs_saved=q.inputs_saved,
               count=q.count, done=done, remaining=q.count - finished, results=results)
    if hint:
        out["hint"] = hint
    return out
