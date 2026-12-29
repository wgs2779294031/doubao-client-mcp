"""Correlate rendered messages across polls without persisting their text."""
import hashlib
import re


def fingerprint(text):
    normalized = re.sub(r"\s+", "", text or "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def attachment_hashes(names):
    """Keep duplicates and significant whitespace, never store plaintext file names."""
    return sorted(hashlib.sha256(name.encode("utf-8")).hexdigest() for name in names)


def message_id(node):
    return str(node.get("id") or node.get("message_id") or "")


def generation_notice(text):
    """The client may put the queue receipt first or after an introduction."""
    return bool(re.search(r"^\s*本次使用.{1,100}生成，.{1,60}(?:视频|图片)生成好后，我会主动发送给你",
                          text or "", re.M))


def generated_answer(nodes, question_id, receipt_id):
    """Resolve a legacy queue receipt only within its original, visible turn."""
    if not question_id or not receipt_id:
        return ""
    seen = False
    for i, node in enumerate(nodes):
        if not seen:
            seen = message_id(node) == question_id and node.get("role") == "user"
            continue
        if node.get("role") != "assistant":
            break
        if message_id(node) == receipt_id and generation_notice(node.get("t")):
            if node.get("media_card"):
                return receipt_id
            following = nodes[i+1:]
            if (len(following) == 1 and following[0].get("role") == "assistant"
                    and (following[0].get("media_card") or following[0].get("media"))):
                return message_id(following[0])
            break
    return ""


def _signature(node):
    return node.get("role", "") + ":" + fingerprint(node.get("t"))


def baseline(nodes):
    ids = [message_id(n) for n in nodes]
    result = {"prior_ids": ids}
    if ids and not ids[-1]:
        result["prior_hashes"] = [_signature(n) for n in nodes]
    return result


def appended(before, nodes):
    """The old tail must still be visible. Never infer a send from a DOM reset."""
    ids = before.get("prior_ids", [])
    if not ids:
        return nodes
    if ids[-1]:
        for i in reversed(range(len(nodes))):
            if message_id(nodes[i]) == ids[-1]:
                return nodes[i + 1:]
        return None
    if [_signature(n) for n in nodes[:len(ids)]] != before.get("prior_hashes"):
        return None
    return nodes[len(ids):]


def _bind(context, node):
    context["question_id"] = message_id(node)
    context["question_hash"] = fingerprint(node["t"]) if node.get("t") else ""
    context["confirmed"] = True


def _matches_question(context, node):
    text = node.get("t") or ""
    expected = context.get("question_hash")
    if fingerprint(text) == expected:
        return True
    # These exact UI labels are added by the selected skill to the sent bubble.
    # A normal chat must never use prefix or substring matching.
    skill = (context.get("capabilities") or {}).get("skill")
    prefix = {"图片生成": "生成图片：", "视频生成": "生成视频："}.get(skill)
    if not prefix or not text.startswith(prefix):
        return False
    body = text[len(prefix):]
    if fingerprint(body) == expected:
        return True
    if skill == "视频生成":
        # The selected video tool appends a duration and resolution, e.g. ，4s，720p.
        clean = re.sub(r"，\d{1,3}s，\d{3,4}p\Z", "", body)
        return clean != body and fingerprint(clean) == expected
    return False


def _after_question(context, nodes):
    qid = context.get("question_id")
    digest = context.get("question_hash")
    if qid:
        # A turn can be resumed after the original baseline scrolls offscreen.
        for i, n in enumerate(nodes):
            if message_id(n) == qid and n.get("role") == "user":
                if digest and n.get("t") and fingerprint(n["t"]) != digest:
                    return None
                return nodes[i + 1:]
        return None
    if digest:
        fresh = appended(context, nodes)
        if not fresh:
            return None
        # A file upload may render as one or more user messages before the
        # question itself. Unidentified empty placeholders are never skipped.
        if fresh[0].get("role") == "user" and not (fresh[0].get("t") or "").strip():
            expected = context.get("attachment_hashes")
            names = []
            for i, row in enumerate(fresh):
                if row.get("role") != "user" or (row.get("t") or "").strip():
                    break
                files = row.get("attachment_names") or []
                if (not expected or not files or not all(files)
                        or row.get("attachment_count") != len(files)
                        or (message_id(row) and message_id(row) in context.get("prior_ids", []))):
                    return None
                names.extend(files)
            else:
                return None
            if attachment_hashes(names) != expected:
                return None
            fresh = fresh[i:]
        n = fresh[0]
        if (n.get("role") != "user" or not _matches_question(context, n)
                or (message_id(n) and message_id(n) in context.get("prior_ids", []))):
            return None
        _bind(context, n)
        return fresh[1:]

    # A direct wait(conversation_id) has no saved send. Anchor it to the latest
    # identifiable user message, including a still-empty user placeholder.
    for i in reversed(range(len(nodes))):
        if nodes[i].get("role") == "user":
            context.update(baseline(nodes[:i]))
            _bind(context, nodes[i])
            return nodes[i + 1:]
    return None


def observe(context, nodes):
    """Return (turn visible, assistant text). A later user ends this turn."""
    choice = context.get("after_choice")
    if choice is not None:
        replies = appended(choice, nodes)
        if replies is None:
            return False, ""
        if replies and replies[0].get("role") == "user":
            if fingerprint(replies[0].get("t")) != choice.get("picked_hash"):
                return False, ""
            replies = replies[1:]
    else:
        replies = _after_question(context, nodes)
        if replies is None:
            return False, ""
    if any(n.get("role") != "assistant" for n in replies):
        return False, ""
    if not replies:
        return True, ""
    answer = replies[-1]
    aid = message_id(answer)
    old = (choice if choice is not None else context).get("prior_ids", [])
    if aid and (aid in old or aid == context.get("question_id")):
        return False, ""
    context["answer_id"] = aid
    return True, answer.get("t") or ""


def panel_key(panel):
    return (panel.get("question", ""), panel.get("step", ""),
            bool(panel.get("multi")),
            tuple((c.get("index"), c.get("title"), c.get("desc", ""))
                  for c in panel.get("choices", [])))
