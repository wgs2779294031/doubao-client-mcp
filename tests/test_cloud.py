# -*- coding: utf-8 -*-
"""云电脑工作目录的纯函数测试（不需要客户端）。

路径规律是实测来的：在云电脑里 `pwd` 返回 /home/user/Doubao/chats/<会话ID>。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from doubao_client_mcp.cdp_client import cloud_workdir  # noqa: E402

CASES = []


def case(name, got, want):
    CASES.append((name, got, want))


def main():
    case("正常会话 ID",
         cloud_workdir("3845812244181"),
         "/home/user/Doubao/chats/3845812244181")
    case("两边空白会被去掉",
         cloud_workdir("  1234567890123  "),
         "/home/user/Doubao/chats/1234567890123")
    case("空会话返回空串", cloud_workdir(""), "")
    case("None 不炸", cloud_workdir(None), "")

    failed = 0
    for name, got, want in CASES:
        if got == want:
            print("PASS", name)
        else:
            print("FAIL", name, "\n  got ", repr(got), "\n  want", repr(want))
            failed += 1
    print("\n%d/%d 条通过" % (len(CASES) - failed, len(CASES)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
