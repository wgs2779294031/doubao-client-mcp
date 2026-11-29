# -*- coding: utf-8 -*-
"""
审计脚本自检：用假样本验证每个模式都能检出。

本文件所有样本都是虚构值，不含任何真实个人信息，
因此 audit.py 把它排除在扫描范围之外。

用法：
    python audit_selftest.py      # 全部检出返回 0，有漏检返回 1
"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import audit

# (期望命中的标签, 假样本)
SAMPLES = [
    ("用户名路径", 'path = "C:\\Users\\alice\\demo"'),
    ("AgentData路径", 'cwd = "D:\\AgentData\\demo"'),
    ("机器名", "host = DESKTOP-EXAMPLE"),
    ("长数字", "uid = 0000000000000000"),
    ("手机号", "tel = 13800000000"),
    ("IP属地", "location = IP属地：示例"),
    ("邮箱", "mail = someone@example.com"),
    ("密钥", "token = EXAMPLE_VALUE_12345"),
]


def main():
    failed = []
    for want, sample in SAMPLES:
        got = [label for label, pat in audit.PATTERNS if pat.search(sample)]
        ok = want in got
        print(("PASS " if ok else "FAIL ") + sample[:56].ljust(56) + " -> " + str(got))
        if not ok:
            failed.append(want)

    # 负样本：正常文本不该被误报（PDF/Word 里含 "DF"，验证边界生效）
    clean = "这是一个普通的说明文本，讲怎么启动客户端；支持 PDF、Word、Excel，没有敏感信息。"
    false_hits = [label for label, pat in audit.PATTERNS if pat.search(clean)]
    if false_hits:
        print("FAIL 负样本被误报 -> " + str(false_hits))
        failed.append("负样本")

    passed = len(SAMPLES) - len([f for f in failed if f != "负样本"])
    print()
    print(f"{passed}/{len(SAMPLES)} 条样本被检出")
    if failed:
        print("有模式失效或误报，需修正：" + "、".join(failed))
        return 1
    print("全部模式有效，且无负样本误报")
    return 0


if __name__ == "__main__":
    sys.exit(main())
