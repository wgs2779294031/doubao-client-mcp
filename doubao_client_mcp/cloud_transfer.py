"""云电脑会话内的文件查询与取回。由调用者持有窗口锁和连接。"""
import hashlib

from .cdp_client import CancelledError, cloud_workdir
from .cloud_fetch import (
    LIST_END, MAX_BYTES, CloudFetchError, chunk_prompt, decode_b64, expected_chars,
    extract_b64_answer, list_prompt, local_save_path, looks_not_found, meta_prompt,
    parse_list_output, parse_meta, plan_chunks, resolve_cloud_path, save_unique,
)


def _list_complete(text):
    return LIST_END in (text or "").splitlines() or (
        looks_not_found(text) and not parse_list_output(text))


def _listing(ask, cid, workdir, directory):
    res = ask(list_prompt(directory), _list_complete)
    text = res.get("text") or ""
    lines = [s for s in text.splitlines() if s.strip() and not s.strip().startswith(("```", "~~~"))]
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


def transfer(db, conversation_id="", path="", dest="", timeout=240,
             max_bytes=None, cancel=None, tick=None, **options):
    """列目录或取回单个文件。所有追问前后都检查当前会话。"""
    tick = tick or (lambda message: None)
    limit = MAX_BYTES if not max_bytes else int(max_bytes)
    cid = (conversation_id or "").strip()
    if cid:
        db.open_conversation(cid)
    else:
        cid = (db.current_conversation() or {}).get("conversation_id") or ""
    if not cid:
        raise CloudFetchError("请指定云电脑会话 ID 或切换到目标会话", reason="no_conversation")

    def check_window():
        if cancel and cancel():
            raise CancelledError("请求被调用方取消")
        if (db.current_conversation() or {}).get("conversation_id") != cid:
            raise CloudFetchError("窗口已切离目标会话", reason="conversation_changed",
                                  detail={"conversation_id": cid})

    def ask(prompt, check):
        check_window()
        res = db.ask_until(prompt, check=check, timeout=timeout, cancel_check=cancel)
        check_window()
        reason = res.get("reason") or res.get("status")
        if reason == "timeout":
            raise CloudFetchError("等待云端回复超时", reason="timeout",
                                  detail={"conversation_id": cid})
        if not res.get("ok") and reason and reason != "stable":
            raise CloudFetchError("云端请求未完成", reason=reason,
                                  detail={"conversation_id": cid})
        return res

    check_window()
    if "云电脑" not in (db.current_env() or ""):
        return dict(ok=False, status="not_cloud", conversation_id=cid,
                    error="当前会话不是云电脑环境", hint="本地会话产物请查看 artifacts")
    state = db.task_state()
    if state.get("break_visible"):
        return dict(ok=False, status="running", conversation_id=cid, progress=state,
                    hint="请先用 doubao_wait 等待当前任务完成")

    workdir = cloud_workdir(cid)
    raw_path = str(path or "").strip().replace("\\", "/")
    target = resolve_cloud_path(raw_path, workdir) or workdir
    if not raw_path or raw_path.endswith("/"):
        directory = target.rstrip("/") or "/"
        tick("列云电脑目录：%s" % directory)
        return _listing(ask, cid, workdir, directory)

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
    parts = []
    for idx, (first, last) in enumerate(chunks, 1):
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
        parts.append(got)
    raw = decode_b64("".join(parts)) if chunks else b""
    if len(raw) != size:
        raise CloudFetchError("解码后大小与云端不同", reason="size_mismatch")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != want_sha:
        raise CloudFetchError("sha256 校验失败", reason="sha_mismatch",
                              detail={"cloud_sha256": want_sha, "local_sha256": actual_sha})
    check_window()
    local_path = save_unique(local_save_path(cid, target, dest), raw)
    return dict(ok=True, status="done", mode="get", conversation_id=cid,
                cloud_path=target, local_path=local_path, size=size, sha256=actual_sha,
                verified=True, chunks=len(chunks))
