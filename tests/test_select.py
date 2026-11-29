# -*- coding: utf-8 -*-
"""
回答选择逻辑的单元测试（纯函数，不需要客户端）

核心场景：整段历史被重渲染、提问气泡之前全是旧消息时，
不能把旧回答当成本轮结果——这是 2026-11-29 实测踩到的真实故障。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cdp_client import DoubaoCDP


def N(text, i):
    return {"t": text, "i": i, "len": len(text), "y": 0}


CASES = [
    (
        "没有提问气泡时不返回任何旧回答",
        [N("上一轮的提问", 0), N("上一轮的回答" * 8, 1)],
        "这一轮的提问",
        ("", False),
    ),
    (
        "提问之后取回答",
        [N("问题A", 0), N("回答内容足够长足够长", 1)],
        "问题A",
        ("回答内容足够长足够长", True),
    ),
    (
        "旧问答在前、只取新问答",
        [N("旧问", 0), N("旧答" * 20, 1), N("新问", 2), N("新答" * 12, 3)],
        "新问",
        ("新答" * 12, True),
    ),
    (
        "已看到提问但还没有回答",
        [N("新问", 0)],
        "新问",
        ("", True),
    ),
    (
        "提问气泡带少量前缀也能匹配",
        [N("前缀" + "这是一个很长的问题" * 2, 0), N("回答" * 10, 1)],
        "这是一个很长的问题" * 2,
        ("回答" * 10, True),
    ),
    (
        "提问有空格差异也能匹配",
        [N("你 好 世 界", 0), N("回答内容够长了", 1)],
        "你好世界",
        ("回答内容够长了", True),
    ),
]


def main():
    failed = 0
    for name, nodes, question, want in CASES:
        got = DoubaoCDP._pick_answer(nodes, question)
        ok = got == want
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            failed += 1
            print("   期望:", want)
            print("   实际:", got)
    print()
    if failed:
        print(f"{failed}/{len(CASES)} 条失败")
        return 1
    print(f"{len(CASES)}/{len(CASES)} 条通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
