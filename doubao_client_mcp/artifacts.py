"""按本轮基线、文件面板和会话专属目录识别本地产物。"""
import json
import os
import re
import stat
import time

MEDIA_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mp3", ".wav",
             ".m4a", ".flac", ".ogg", ".opus", ".aac", ".webp", ".gif")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _roots(today, start):
    """只遍历本轮时间跨度内存在的日期目录，兼容自定义根目录。"""
    yield today
    date = os.path.basename(today)
    if not start or not _DAY.fullmatch(date):
        return
    first = time.strftime("%Y-%m-%d", time.localtime(start))
    if first >= date:
        return
    parent = os.path.dirname(today)
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        if _DAY.fullmatch(name) and first <= name < date:
            yield os.path.join(parent, name)


def _redirected(path):
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path)


def _panel_paths(db):
    try:
        context = getattr(db, "turn_context", {}) or {}
        script = db._ART_JS.replace("__ANSWER_ID__", json.dumps(context.get("answer_id") or ""))
        raw = db.ev(script, timeout=10000, read_only=True)
        paths = json.loads(raw) if raw else []
    except Exception:
        return []
    if not isinstance(paths, list):
        return []
    return [os.path.normpath(p) for p in paths
            if isinstance(p, str) and "\x00" not in p and os.path.isabs(p)
            and not p.startswith(("//", "\\\\"))]


def collect_local(db, since_ts=0, limit=20, baseline=None):
    """仅面板路径及其所在的会话子目录可以交付。共享目录只提供候选。"""
    db.artifact_candidates = []
    context = getattr(db, "turn_context", None)
    if not isinstance(context, dict):
        context = {}
    start = context.get("started_at") or since_ts
    if context.get("baseline") is not None:
        baseline = context["baseline"]
    baseline = baseline or {}
    cid = context.get("conversation_id")
    if cid and (db.current_conversation() or {}).get("conversation_id") != cid:
        return []

    roots = list(_roots(os.path.abspath(db._chats_root()), start))
    panel = _panel_paths(db)
    if cid and (db.current_conversation() or {}).get("conversation_id") != cid:
        return []
    confirmed = set(context.get("artifact_dirs") or [])
    for path in panel:
        if not os.path.isfile(path) or _redirected(path):
            continue
        for root in roots:
            key = _key(root) + os.sep
            if _key(path).startswith(key):
                parts = _key(path)[len(key):].split(os.sep)
                if len(parts) >= 2:
                    confirmed.add(os.path.join(_key(root), parts[0]))
    context["artifact_dirs"] = sorted(confirmed)

    found, candidates, seen = [], [], set()
    extensions = tuple(db._ART_EXT) + MEDIA_EXT

    def consider(path, source):
        if not path.lower().endswith(extensions):
            return
        key = _key(path)
        if key in seen:
            return
        seen.add(key)
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            return
        if not stat.S_ISREG(info.st_mode):
            return
        mt = info.st_mtime
        old = baseline.get(key)
        if old is not None and abs(old - mt) < 1e-6:
            return
        if start and mt < start:
            return
        item = dict(path=path, name=os.path.basename(path), size=info.st_size,
                    mtime=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt)),
                    source=source)
        (candidates if source == "unconfirmed" else found).append(item)

    for path in panel:
        consider(path, "panel")
    for root in roots:
        if _redirected(root):
            continue
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not _redirected(os.path.join(folder, d))]
            directory = _key(folder) + os.sep
            known = any(directory.startswith(d + os.sep) for d in confirmed)
            for name in files:
                consider(os.path.join(folder, name), "conversation_dir" if known else "unconfirmed")
    count = max(0, int(limit))
    candidates.sort(key=lambda x: x["mtime"], reverse=True)
    db.artifact_candidates = candidates[:count]
    found.sort(key=lambda x: (x["source"] == "panel", x["mtime"]), reverse=True)
    return found[:count]
