# -*- coding: utf-8 -*-
"""
工作台 / 技能清单整理的单元测试（纯函数，不需要客户端/CDP）

钉住三件事：
  1) 按「分类 + 名字」排序，同一分类聚在一起；
  2) 关键词能命中名字、简介、分类任一处；
  3) limit 截断，但 total 仍是过滤后的总数。
失败返回 1。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cdp_client import pick_library_items

RAW = [
    {"name": "写作工作台", "cat": "推荐", "lines": ["把想法写成稿", "使用"], "key": "a"},
    {"name": "金融投研工作台", "cat": "推荐", "lines": ["看财报写研报", "使用"], "key": "b"},
    {"name": "Word 文档处理与检查", "cat": "办公管理",
     "lines": ["读改 Word", "已使用 57.9 万次", "安装"], "key": "c"},
]


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  " + detail))
    return 0 if cond else 1


def main() -> int:
    bad = 0

    r = pick_library_items(RAW)
    names = [x["name"] for x in r["items"]]
    # 分类按码位排序，分类内按名字码位排序（Word < 写 < 金）
    bad += check("按分类聚在一起且分类内按名字排",
                 names == ["Word 文档处理与检查", "写作工作台", "金融投研工作台"], str(names))
    bad += check("desc 取首行、extra 取其余",
                 r["items"][0]["desc"] == "读改 Word"
                 and r["items"][0]["extra"] == ["已使用 57.9 万次", "安装"],
                 str(r["items"][0]))

    r2 = pick_library_items(RAW, keyword="研报")
    bad += check("关键词命中简介", [x["name"] for x in r2["items"]] == ["金融投研工作台"],
                 str([x["name"] for x in r2["items"]]))

    r3 = pick_library_items(RAW, keyword="办公")
    bad += check("关键词命中分类", [x["name"] for x in r3["items"]] == ["Word 文档处理与检查"])

    r4 = pick_library_items(RAW, limit=2)
    bad += check("limit 截断但 total 是过滤后总数",
                 len(r4["items"]) == 2 and r4["total"] == 3,
                 f"returned={len(r4['items'])} total={r4['total']}")

    r5 = pick_library_items(RAW, keyword="不存在的东西")
    bad += check("关键词无命中返回空", r5["items"] == [] and r5["total"] == 0)

    print()
    if bad:
        print(f"{bad} 条失败")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
