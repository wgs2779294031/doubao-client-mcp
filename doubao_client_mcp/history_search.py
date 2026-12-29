"""Bounded foreground history reads. Only explicit export writes a file."""
import json
from pathlib import Path
import re
import time

from .cdp_client import CancelledError, CDPError, conv_id_from_url
from .cloud_fetch import save_unique


# Check and navigate in one UI turn. Never retry a navigation after a lost reply.
_FRAME = r"""([expected, target]) => {
  const cid = (location.pathname.match(/\/chat\/([\w-]+)/) || [])[1] || '';
  if (cid !== expected) return {cid, blocked:'会话已切换'};
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const any = sel => [...document.querySelectorAll(sel)].some(visible);
  const input = document.querySelector('[data-testid="chat_input_input"]');
  if (!input) return {cid, blocked:'页面未就绪'};
  if (any('[role="dialog"],[role="alertdialog"],[class*="interaction-options"]'))
    return {cid, blocked:'正在交互'};
  if (any('[data-testid*="break_button"]') ||
      /已处理\s*\d+\s*分\s*\d+\s*秒/.test((document.querySelector('main') || document.body).innerText))
    return {cid, blocked:'正在生成'};
  const box = input.closest('[data-testid="chat_input"]') || input;
  if ((input.value || input.innerText || '').replace(/[\s\u200b]/g, '') ||
      [...box.querySelectorAll('input[type=file]')].some(e => e.files.length) ||
      [...box.querySelectorAll('[class*="attachment"],[data-testid*="file_card"],[data-testid*="file_item"],[data-testid="chat_input_question_close_button"]')].some(visible))
    return {cid, blocked:'有未发送的草稿或附件'};
  const ids = [...document.querySelectorAll('[data-testid="message_content"]')]
    .map(e => e.closest('[data-message-id]')?.getAttribute('data-message-id')).filter(Boolean);
  if (target) {
    const link = document.querySelector('a[href="/chat/'+target+'"]');
    if (link) link.click();
    else location.href = '/chat/'+target;
  }
  return {cid, ids};
}"""


def _frame(db, expected, target=""):
    state = db.ev("(%s)(%s)" % (_FRAME, json.dumps([expected, target])),
                  timeout=6000, read_only=not target)
    if not isinstance(state, dict) or "cid" not in state:
        raise CDPError("无法核对会话界面")
    return state


def _validate(cid):
    if (not isinstance(cid, str) or not re.fullmatch(r"[\w-]{4,64}", cid, re.ASCII)
            or conv_id_from_url("/chat/" + cid) != cid):
        raise ValueError("请提供有效的会话 ID")
    return cid


def _check(cancel):
    if cancel and cancel():
        raise CancelledError("历史读取已取消")


class _Reader:
    def __init__(self, db, cancel):
        self.db, self.cancel = db, cancel
        self.interrupted = False
        _check(cancel)
        self.current = self.original = db.current_conversation().get("conversation_id")
        if not self.original:
            raise CDPError("当前页没有可恢复的会话 ID，请先打开一个会话")

    def guard(self, target="", restoring=False):
        if not restoring:
            _check(self.cancel)
        state = _frame(self.db, self.current, target)
        if state["cid"] != self.current or state.get("blocked"):
            self.interrupted = True
            raise CDPError(state.get("blocked") or "会话已切换")
        return state["ids"]

    def move(self, cid, restoring=False):
        if self.current == cid:
            return
        old_ids = set(self.guard(cid, restoring))
        previous = self.current
        self.current = cid
        arrived = False
        for _ in range(40):
            time.sleep(0.25)
            if not restoring:
                _check(self.cancel)
            state = _frame(self.db, cid)
            if not arrived and state["cid"] == previous:
                continue
            if state["cid"] != cid:
                self.interrupted = True
                raise CDPError("用户已切换会话，停止读取")
            arrived = True
            if state.get("blocked") == "页面未就绪":
                continue
            if state.get("blocked"):
                self.interrupted = True
                raise CDPError(state["blocked"])
            if restoring or (state["ids"] and not old_ids.intersection(state["ids"])):
                return
        raise CDPError("目标会话未就绪，无法确认消息归属")

    def read(self, cid):
        self.move(cid)
        self.guard()
        data = self.db.history(limit=0, max_chars=0, checkpoint=self.guard)
        self.guard()
        if data.get("conversation_id") != cid:
            raise CDPError("历史返回的会话 ID 不符，已丢弃")
        ids = [m.get("message_id") for m in data["messages"]]
        if not all(isinstance(mid, str) and mid for mid in ids) or len(set(ids)) != len(ids):
            raise CDPError("历史消息 ID 缺失或重复")
        return data

    def restore(self, result):
        try:
            if not self.interrupted:
                self.move(self.original, restoring=True)
            result["restored"] = self.db.current_conversation().get("conversation_id") == self.original
        except CDPError as exc:
            result["restore_error"] = str(exc)
            result["restored"] = False


def search(db, query, conversation_ids=None, limit=20, max_conversations=5, cancel=None):
    """Literal, case-insensitive message search in explicit IDs or a visible sidebar sample."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("检索词不能为空")
    if any(type(n) is not int or n < 1 for n in (limit, max_conversations)):
        raise ValueError("limit 和 max_conversations 必须是正整数")
    visible = conversation_ids is None
    if not visible and (not isinstance(conversation_ids, list) or not conversation_ids):
        raise ValueError("请提供非空的会话 ID 列表，省略时才会查侧栏")
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    issues, matches, scanned = [], [], []
    result = dict(scope="visible_sidebar" if visible else "explicit", scanned=scanned,
                  matches=matches, issues=issues, restored=False)
    reader = None
    cid = None
    ids = []
    try:
        reader = _Reader(db, cancel)
        if visible:
            rows = db.list_conversations(limit=max_conversations + 1)
            conversation_ids = [row["conversation_id"] for row in rows]
        ids = list(dict.fromkeys(_validate(value) for value in conversation_ids))
        if not ids:
            issues.append({"reason": "未读取到可见侧栏会话"})
        if len(ids) > max_conversations:
            issues.append({"reason": "max_conversations"})
        for cid in ids[:max_conversations]:
            if len(matches) >= limit:
                issues.append({"reason": "limit"})
                break
            data = reader.read(cid)
            scanned.append(cid)
            if not data.get("complete"):
                issues.append({"conversation_id": cid, "reason": "历史扫描不完整"})
            for msg in data["messages"]:
                _check(cancel)
                hit = pattern.search(msg["text"])
                if hit:
                    if len(matches) == limit:
                        issues.append({"reason": "limit"})
                        break
                    matches.append(dict(conversation_id=cid, title=data.get("title"),
                                        message_id=msg["message_id"], role=msg["role"],
                                        snippet=msg["text"][max(0, hit.start()-80):hit.end()+80]))
            if issues and issues[-1]["reason"] == "limit":
                break
    except CancelledError:
        raise
    except CDPError as exc:
        issues.append({"conversation_id": cid, "reason": str(exc)})
    finally:
        if reader:
            reader.restore(result)
    return dict(result, ok=bool(scanned), partial=bool(issues), count=len(matches),
                unscanned=ids[len(scanned):])


def _markdown(payload):
    lines = ["# " + payload["conversation_id"], ""]
    for msg in payload["messages"]:
        # Quoting the whole message as code preserves indentation and inert HTML.
        text = msg["text"]
        if not text.strip() and msg.get("kind") in ("image", "video"):
            label = "图片" if msg["kind"] == "image" else "视频"
            lines.extend(["## %s · %s" % (msg["role"], msg["message_id"]), "",
                          "[%s消息，未嵌入文件]" % label, ""])
            continue
        fence = "`" * max([3] + [len(run) + 1 for run in re.findall(r"`+", text)])
        lines.extend(["## %s · %s" % (msg["role"], msg["message_id"]), "", fence,
                      text, fence, ""])
    return "\n".join(lines)


def export_history(db, conversation_id, destination, after_message_id="", cancel=None):
    """Publish only a complete, anchored slice, never advancing past a gap."""
    cid = _validate(conversation_id)
    dest = Path(destination).expanduser()
    if (not dest.is_absolute() or dest.suffix.lower() not in (".json", ".md", ".markdown")
            or dest.is_reserved() or ":" in dest.name):
        raise ValueError("请提供 JSON 或 Markdown 文件的绝对路径")
    if not isinstance(after_message_id, str):
        raise ValueError("after_message_id 必须为字符串")
    result = dict(ok=False, conversation_id=cid, restored=False, partial=True)
    reader = None
    try:
        reader = _Reader(db, cancel)
        data = reader.read(cid)
        if not data.get("complete"):
            raise CDPError("历史扫描不完整，未导出")
        messages = data["messages"]
        if after_message_id:
            ids = [m["message_id"] for m in messages]
            if after_message_id not in ids:
                raise CDPError("未找到增量起点，未导出")
            messages = messages[ids.index(after_message_id)+1:]
        cursor = messages[-1]["message_id"] if messages else after_message_id
        payload = dict(conversation_id=cid, title=data.get("title"), messages=messages,
                       after_message_id=after_message_id, next_message_id=cursor)
        body = (json.dumps(payload, ensure_ascii=False, indent=2) if dest.suffix.lower() == ".json"
                else _markdown(payload))
        _check(cancel)
        path = save_unique(str(dest), body.encode("utf-8"))
        result.update(ok=True, partial=False, count=len(messages), next_message_id=cursor, path=path)
    except CancelledError:
        raise
    except (CDPError, OSError) as exc:
        result["error"] = str(exc)
    finally:
        if reader:
            reader.restore(result)
    return result
