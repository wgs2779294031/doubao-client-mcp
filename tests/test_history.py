# -*- coding: utf-8 -*-
"""
历史正文整理的单元测试（纯函数，不需要客户端/CDP）

钉住四件事：
  1) 按滚动坐标排时间顺序，不按扫描到的先后；
  2) 没有正文的占位块丢掉（客户端会卸载滚远的老消息正文）；
  3) limit 只留最近 N 条，0 表示全量；
  4) 超长正文截断并计数。
失败返回 1。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cdp_client import shape_history

RAW = [
    {"id": "m3", "role": "assistant", "top": 300, "text": "第三个回答", "kind": "text"},
    {"id": "m1", "role": "user", "top": 100, "text": "第一个问题", "kind": "text"},
    {"id": "m2", "role": "assistant", "top": 200, "text": "", "kind": "other"},
    {"id": "m4", "role": "user", "top": 400, "text": "   ", "kind": "other"},
    {"id": "m5", "role": "assistant", "top": 500, "text": "第五个回答", "kind": "text"},
]

LONG = "字" * 60


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  " + detail))
    return 0 if cond else 1


def main() -> int:
    bad = 0

    r = shape_history(RAW)
    texts = [m["text"] for m in r["messages"]]
    bad += check("按 top 排时间顺序", texts == ["第一个问题", "第三个回答", "第五个回答"],
                 str(texts))
    bad += check("空正文占位块被丢掉", r["scanned"] == 5 and r["with_text"] == 3,
                 f"scanned={r['scanned']} with_text={r['with_text']}")

    r2 = shape_history(RAW, limit=2)
    bad += check("limit 只留最近 2 条",
                 [m["text"] for m in r2["messages"]] == ["第三个回答", "第五个回答"],
                 str([m["text"] for m in r2["messages"]]))

    r3 = shape_history(RAW, limit=0)
    bad += check("limit=0 全量", len(r3["messages"]) == 3, str(len(r3["messages"])))

    r4 = shape_history(
        [{"id": "x", "role": "assistant", "top": 1, "text": LONG, "kind": "text"}],
        limit=0, max_chars=10)
    bad += check("超长正文被截断并计数",
                 r4["clipped"] == 1 and r4["messages"][0]["text"].startswith("字" * 10)
                 and r4["messages"][0]["text"].endswith("（已截断）"),
                 r4["messages"][0]["text"])

    r5 = shape_history(
        [{"id": "x", "role": "assistant", "top": 1, "text": LONG, "kind": "text"}],
        limit=0, max_chars=0)
    bad += check("max_chars=0 不截断",
                 r5["clipped"] == 0 and len(r5["messages"][0]["text"]) == len(LONG))

    r6 = shape_history([{"id": "y", "role": "assistant", "top": 0,
                         "text": "来自页面数据", "kind": "text", "from": "fiber"}])
    bad += check("保留正文来源标记", r6["messages"][0]["from"] == "fiber")

    print()
    if bad:
        print(f"{bad} 条失败")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
