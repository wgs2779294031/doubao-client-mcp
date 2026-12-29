# -*- coding: utf-8 -*-
"""
回复文本提取的单元测试（纯函数，不需要客户端/CDP）

覆盖：尾部元信息剥离、正文里以「今天」开头的行不被误删、问题回显去除。
失败返回 1。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cdp_client import DoubaoCDP

extract = DoubaoCDP._extract_reply

CASES = [
    (
        "尾部元信息被剥掉",
        "共用时 5 分 7 秒\n第一行正文\n第二行正文\n免费\n今天 02:29",
        "问题",
        "第一行正文\n第二行正文",
    ),
    (
        "正文中间的「今天」不被删",
        "今天我们来聊聊这个客户端\n第二行\n免费\n今天 02:29",
        "问题",
        "今天我们来聊聊这个客户端\n第二行",
    ),
    (
        "开头的提问回显被去掉",
        "这个目录里有什么\n目录里有 3 张图片。\n免费\n今天 02:29",
        "这个目录里有什么",
        "目录里有 3 张图片。",
    ),
    (
        "只有元信息时回退原文",
        "免费\n今天 02:29",
        "问题",
        "免费\n今天 02:29",
    ),
    (
        "正常多行正文原样保留",
        "第一段\n\n第二段\n第三段",
        "问题",
        "第一段\n\n第二段\n第三段",
    ),
]


def main():
    failed = 0
    for name, raw, question, want in CASES:
        got = extract(raw, question)
        ok = got == want
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            failed += 1
            print("   期望: " + repr(want))
            print("   实际: " + repr(got))
    print()
    if failed:
        print(f"{failed}/{len(CASES)} 条失败")
        return 1
    print(f"{len(CASES)}/{len(CASES)} 条通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
