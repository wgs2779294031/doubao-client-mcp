"""Correlate rendered messages across polls without persisting their text."""
import hashlib
import re


def fingerprint(text):
    normalized = re.sub(r"\s+", "", text or "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def message_id(node):
    return str(node.get("id") or node.get("message_id") or "")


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
        n = fresh[0]
        if (n.get("role") != "user" or fingerprint(n.get("t")) != digest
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
