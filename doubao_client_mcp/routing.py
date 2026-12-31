"""按实时菜单选一个完整名称，仅在本地比较文字，不切模型、不联网、不保存问题。

preferred 是严格的有序全名列表。否则按任务与菜单标签启发式排序，标签不代表
性能、费用或联网能力。同类优先常规版本，再按菜单原顺序。调用方仍需核对点击结果。
"""
from collections import Counter
import re


STRATEGIES = ("auto", "fast", "reasoning", "code", "research", "balanced")

# 仅识别较明确的任务信号。普通对话交给客户端自动选。
_SIGNALS = (
    ("code", r"写代码|写脚本|编程|调试|修复报错|代码审查|重构|单元测试|\b(?:python|javascript|sql|debug|refactor)\b"),
    ("research", r"调研|查证|检索|查资料|文献综述|核实来源|\b(?:research|fact[ -]?check)\b"),
    ("reasoning", r"推理|推导|论证|证明题|数学证明|逐步分析|\b(?:prove|derive|reasoning)\b"),
    ("fast", r"快速回答|简短回答|一句话|简要概括|\b(?:briefly|quick answer)\b"),
)
_LABELS = {
    "自动": r"^(?:自动|auto)$",
    "快速": r"\b(?:flash|lite|fast|turbo)\b|高速|快速|轻量",
    "推理": r"\b(?:thinking|reasoning)\b|推理|深度思考|^专家$",
    "代码": r"\b(?:code|coder|coding)\b|编程|代码",
    "研究": r"\bresearch\b|深度研究|深度调研",
    "Pro": r"\bpro\b(?!\s*高速)",
    "均衡": r"\b(?:balanced|standard)\b|均衡|标准",
}
_ORDER = {
    "fast": ("快速", "自动"),
    "reasoning": ("推理", "Pro", "自动"),
    "code": ("代码", "推理", "Pro", "自动"),
    "research": ("研究", "推理", "Pro", "自动"),
    "balanced": ("自动", "均衡", "Pro", "快速"),
}


def choose(models, strategy="auto", question="", preferred=None):
    """models 接受 list_models() 的首行全名列表，重复项不能唯一点击。"""
    result = {"ok": False, "model": None, "strategy": strategy, "resolved_strategy": strategy}

    def fail(reason):
        return dict(result, reason=reason, error=reason)

    if strategy not in STRATEGIES:
        return fail("未知选模策略")
    if not isinstance(models, (list, tuple)) or not isinstance(question, str):
        return fail("模型菜单或问题格式错误")

    counts = Counter(m for m in models if isinstance(m, str) and m.strip())
    names = [m for m, count in counts.items() if count == 1 and m == m.strip()
             and not re.search(r"[\r\n]|\s+(?:最高|极高|高|中|低|自动)$", m)]
    if preferred is not None:
        if not isinstance(preferred, (list, tuple)) or not all(
                isinstance(m, str) and m.strip() for m in preferred):
            return fail("preferred 需要模型完整名称列表")
        for name in preferred:
            if name in names:
                return dict(result, ok=True, model=name, reason="按偏好顺序唯一匹配完整名称")
        return fail("偏好名单中没有可唯一匹配的模型，请核对实时菜单全名")

    target = strategy
    if strategy == "auto":
        target = next((key for key, pattern in _SIGNALS if re.search(pattern, question, re.I)),
                      "balanced")
        result["resolved_strategy"] = target
    names.sort(key=lambda m: bool(re.search(r"限时|临时|测试版|体验版|预览|\b(?:preview|beta)\b", m, re.I)))
    for label in _ORDER[target]:
        for name in names:
            if re.search(_LABELS[label], name, re.I):
                reason = f"{target} 策略按菜单标签「{label}」推荐，未验证模型能力"
                return dict(result, ok=True, model=name, reason=reason)
    return fail("没有可唯一匹配的合适标签，请用 preferred 指定实时菜单全名")


def for_send(models, strategy, question, preferred, verify_models=None, allow_fast_fallback=False):
    """Check the whole review panel on the first live menu before spending a call."""
    for name in verify_models or ():
        if not choose(models, preferred=[name])["ok"]:
            msg = ("当前模式下无法唯一匹配模型「%s」，尚未提问。"
                   "请核对实时菜单完整名称。跳转工作模式的入口不能作为对话模型。" % name)
            return dict(ok=False, error=msg, reason=msg, model=None)
    result = choose(models, strategy, question, preferred)
    if (not result["ok"] and allow_fast_fallback and preferred is None
            and strategy in ("reasoning", "code", "research") and models == ["快速"]):
        # Only implicit smart routing can adapt to a chat menu with a single
        # usable model. Never opt the user into the separate work environment.
        result = dict(choose(models, "fast"), strategy=strategy, fallback=True,
                      reason="当前普通对话只有「快速」可用，已使用快速回答。未切换至工作模式。")
    return result
