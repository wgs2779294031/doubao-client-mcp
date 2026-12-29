"""云电脑会话内的文件查询与取回。由调用者持有窗口锁和连接。"""
import hashlib
import os

from .cdp_client import BlockedDialog, CDPError, CancelledError, DoubaoCDP, cloud_workdir
from .cloud_cache import ChunkCache
from .cloud_fetch import (
    B64_LINE, CHUNK_LINES,
    LIST_END, MAX_BYTES, CloudFetchError, chunk_prompt, decode_b64, expected_chars,
    extract_b64_answer, list_prompt, local_save_path, looks_not_found, meta_prompt,
    output_lines, parse_list_output, parse_meta, plan_chunks, resolve_cloud_path, save_unique,
)


def _list_complete(text):
    return LIST_END in (text or "").splitlines() or (
        looks_not_found(text) and not parse_list_output(text))


def _listing(ask, cid, workdir, directory):
    res = ask(list_prompt(directory), _list_complete)
    text = res.get("text") or ""
    lines = [s for s in output_lines(text) if s.strip() and not s.strip().startswith(("```", "~~~"))]
    files = parse_list_output(text)
    done = bool(lines and lines[-1] == LIST_END and len(lines) == len(files) + 1)
    result = dict(mode="list", conversation_id=cid, cloud_dir=directory,
                  cloud_workdir=workdir, count=len(files), files=files)
    if not done or not res.get("ok"):
        if looks_not_found(text) and not files:
            return dict(result, ok=False, status="not_found", error="云端目录不存在或读不到")
        return dict(result, ok=False, status="list_incomplete", error="未取得完整的云端目录列表")
    return dict(result, ok=True, status="done", note=None if files else "云端目录下没有文件",
                hint="用 doubao_cloud_get(conversation_id=..., path=云端路径) 取某个文件")


def _meta_ready(text):
    meta = parse_meta(text)
    if meta["size"] is not None and meta["sha256"]:
        return True
    if looks_not_found(text):
        raise CloudFetchError("云端读不到这个文件", reason="not_found",
                              hint="请先列出目录确认路径，沙箱回收后旧文件也会消失")
    return False


MAX_BATCH = 8


def transfer(db, conversation_id="", path="", dest="", timeout=240,
             max_bytes=None, cancel=None, tick=None, paths=None, cache=True,
             pending=None, reserve_manifest=False, budget=None, before_send=None, **options):
    """列目录或取回文件。每次追问前通过可选的 budget() 获取流程剩余秒数。"""
    if cancel and cancel():
        raise CancelledError("请求被调用方取消")
    if not isinstance(cache, bool):
        raise CloudFetchError("cache 必须是布尔值", reason="invalid_arguments")
    if paths is not None:
        if (path or not isinstance(paths, list) or not 1 <= len(paths) <= MAX_BATCH
                or any(not isinstance(p, str) or not p.strip()
                       or p.strip().endswith(("/", "\\")) for p in paths)):
            raise CloudFetchError("paths 应包含 1 至 %d 个文件路径，不能同时指定 path" % MAX_BATCH,
                                  reason="invalid_arguments")
    tick = tick or (lambda message: None)
    limit = MAX_BYTES if not max_bytes else int(max_bytes)
    cid = (conversation_id or "").strip()
    if cid:
        db.open_conversation(cid)
    else:
        cid = (db.current_conversation() or {}).get("conversation_id") or ""
    if not cid:
        raise CloudFetchError("请指定云电脑会话 ID 或切换到目标会话", reason="no_conversation")

    def check_window(initial=False):
        if cancel and cancel():
            raise CancelledError("请求被调用方取消")
        if (db.current_conversation() or {}).get("conversation_id") != cid:
            raise CloudFetchError("窗口已切离目标会话", reason="conversation_changed",
                                  detail={"conversation_id": cid})
        if not initial and (db.current_env() or "").strip() != "云电脑":
            raise CloudFetchError("当前执行环境已变化，未继续取回", reason="not_cloud")

    def ask(prompt, check):
        nonlocal before_send
        check_window()
        dialog = db.blocking_dialog()
        if isinstance(dialog, dict) and dialog:
            raise BlockedDialog("有弹窗待处理，未发送云端追问", dialog=dialog, conversation_id=cid)
        panel = db.choices()
        if isinstance(panel, dict) and panel.get("choices"):
            DoubaoCDP._needs_choice(panel, cid)
        wait = timeout
        if budget is not None:
            left = budget()
            if left <= 0:
                raise CloudFetchError("取回时间预算已用完，未发送下一条云端追问", reason="timeout",
                                      detail={"conversation_id": cid})
            wait = min(timeout, left)
        if before_send:
            before_send()
            before_send = None
        res = db.ask_until(prompt, check=check, timeout=wait, cancel_check=cancel)
        check_window()
        reason = res.get("reason") or res.get("status")
        if reason == "timeout":
            raise CloudFetchError("等待云端回复超时", reason="timeout",
                                  detail={"conversation_id": cid})
        if not res.get("ok") and reason and reason != "stable":
            raise CloudFetchError("云端请求未完成", reason=reason,
                                  detail={"conversation_id": cid})
        return res

    check_window(initial=True)
    if (db.current_env() or "").strip() != "云电脑":
        return dict(ok=False, status="not_cloud", conversation_id=cid,
                    error="当前会话不是云电脑环境", hint="本地会话产物请查看 artifacts")
    state = db.task_state()
    if state.get("break_visible"):
        return dict(ok=False, status="running", conversation_id=cid, progress=state,
                    hint="请先用 doubao_wait 等待当前任务完成")

    # Pin the first ask_until to the verified page even if the user switches
    # between our preflight and its own pre-send conversation check.
    db.turn_context["conversation_id"] = cid
    db.last_env = {"env": "云电脑"}
    workdir = cloud_workdir(cid)

    def get(target):
        return _download(ask, check_window, tick, cid, target, dest, limit, cache,
                         getattr(db, "port", None), cancel, reserve_manifest=reserve_manifest)

    if paths is not None:
        return _batch(paths, workdir, cid, get, pending, cancel)

    raw_path = str(path or "").strip().replace("\\", "/")
    target = resolve_cloud_path(raw_path, workdir) or workdir
    if not raw_path or raw_path.endswith("/"):
        directory = target.rstrip("/") or "/"
        tick("列云电脑目录：%s" % directory)
        return _listing(ask, cid, workdir, directory)

    return get(target)


def _batch(paths, workdir, cid, get, pending, cancel):
    results, seen = [], {}
    interrupted = None
    for path in paths:
        if cancel and cancel():
            raise CancelledError("请求被调用方取消")
        target = resolve_cloud_path(path, workdir)
        if interrupted:
            result = dict(ok=False, status="skipped", error="前一项中断，未发送请求")
        elif target in seen:
            result = dict(seen[target], duplicate=True)
        else:
            try:
                result = get(target)
            except CancelledError:
                raise
            except CDPError as exc:
                interrupted = (pending(exc, cid) if pending else
                               dict(ok=False, status="interrupted", error=str(exc)))
                result = dict(interrupted, ok=False)
            except CloudFetchError as exc:
                result = dict(ok=False, status=exc.reason, error=str(exc),
                              detail=exc.detail, hint=exc.hint)
                if exc.reason in ("timeout", "conversation_changed", "not_cloud", "send_unknown", "running"):
                    interrupted = result
            except OSError as exc:
                result = dict(ok=False, status="save_failed", error=str(exc))
            seen[target] = result
        results.append(dict(result, path=path, cloud_path=target))
    succeeded = sum(bool(r.get("ok")) for r in results)
    ok = succeeded == len(results)
    summary = dict(ok=ok, status="done" if ok else ("partial" if succeeded else "failed"),
                   conversation_id=cid, mode="batch", count=len(results),
                   succeeded=succeeded, results=results)
    if interrupted:
        summary.update(interrupted)
    return summary


def _download(ask, check_window, tick, cid, target, dest, limit, cache, port, cancel, reserve_manifest=False):
    tick("问云端文件信息：%s" % target)
    res = ask(meta_prompt(target), _meta_ready)
    text = res.get("text") or ""
    if not _meta_ready(text) or not res.get("ok"):
        raise CloudFetchError("云端没返回文件大小和 sha256", reason="meta_failed")
    meta = parse_meta(text)
    size, want_sha = meta["size"], meta["sha256"]
    if size > limit:
        raise CloudFetchError("文件 %d 字节，超过上限 %d 字节" % (size, limit),
                              reason="too_big", detail={"size": size, "max_bytes": limit},
                              hint="可调大 max_bytes，或先在云端压缩、拆分文件")

    chunks = plan_chunks(size)
    store = ChunkCache(port, cid, target, size, want_sha, CHUNK_LINES, cache)
    raw = bytearray()
    reused = 0
    for idx, (first, last) in enumerate(chunks, 1):
        if cancel and cancel():
            raise CancelledError("请求被调用方取消")
        expected = min(size - len(raw), (last - first + 1) * B64_LINE // 4 * 3)
        data = store.load(idx, expected)
        if data is None:
            want = expected_chars(size, first, last)
            tick("取第 %d/%d 段（共 %d 字节）" % (idx, len(chunks), size))
            res = ask(chunk_prompt(target, first, last),
                      lambda t: len(extract_b64_answer(t, want)) >= want)
            got = extract_b64_answer(res.get("text"), want)
            if not res.get("ok") or len(got) != want:
                raise CloudFetchError("第 %d/%d 段没取全" % (idx, len(chunks)),
                                      reason="chunk_failed", detail={
                                          "chunk": idx, "chunks": len(chunks),
                                          "want_chars": want, "got_chars": len(got)})
            data = decode_b64(got)
            if len(data) != expected:
                raise CloudFetchError("解码后大小与云端不同", reason="size_mismatch")
            store.store(idx, data)
        else:
            reused += 1
        raw.extend(data)
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != want_sha:
        store.discard()
        raise CloudFetchError("sha256 校验失败", reason="sha_mismatch",
                              hint="请重新调用以获取完整文件，或传 cache=false 跳过缓存",
                              detail={"cloud_sha256": want_sha, "local_sha256": actual_sha})
    check_window()
    destination = local_save_path(cid, target, dest)
    if reserve_manifest and os.path.basename(destination).casefold() == "manifest.json":
        destination = os.path.join(os.path.dirname(destination), "cloud-manifest.json")
    local_path = (save_unique(destination, raw, reuse_identical=True) if reserve_manifest
                  else save_unique(destination, raw))
    return dict(ok=True, status="done", mode="get", conversation_id=cid,
                cloud_path=target, local_path=local_path, size=size, sha256=actual_sha,
                verified=True, chunks=len(chunks), cached_chunks=reused,
                cache_enabled=store.enabled)
