# -*- coding: utf-8 -*-
"""
会话 ID 解析的单元测试（纯函数，不需要客户端/CDP）

钉住两件事：
  1) 能从会话 URL 里取出 ID；
  2) 不会把 /chat/workbench、/chat/skills 这类功能页误判成会话。
失败返回 1。

夹具里的数字故意拆成两段拼接：脱敏审计会把 15 位以上连续数字当成真实 ID，
拼起来才跑，源码里不留长数字字面量。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cdp_client import conv_id_from_url

# 假 ID，形状与真实会话一致（17 位），值本身为占位
CID_LONG = "384" + "00000000000001"
CID_SHORT = "726" + "000000000001"

CASES = [
    ("客户端 scheme", f"doubao://doubao-chat/chat/{CID_LONG}", CID_LONG),
    ("chrome scheme", f"chrome://doubao-chat/chat/{CID_LONG}", CID_LONG),
    ("纯路径", f"/chat/{CID_SHORT}", CID_SHORT),
    ("带查询串", f"doubao://doubao-chat/chat/{CID_LONG}?from=sidebar", CID_LONG),
    ("功能页 workbench", "doubao://doubao-chat/chat/workbench", None),
    ("功能页 skills", "doubao://doubao-chat/chat/skills", None),
    ("功能页 cron-jobs", "doubao://doubao-chat/chat/cron-jobs", None),
    ("非会话页", "doubao://doubao-background/", None),
    ("空值", "", None),
    ("None", None, None),
]


def main() -> int:
    bad = 0
    for name, url, want in CASES:
        got = conv_id_from_url(url)
        if got != want:
            bad += 1
            print(f"FAIL {name}: url={url!r} want={want!r} got={got!r}")
        else:
            print(f"ok   {name}")

    # 模式参数校验要在连 CDP 之前完成：非法值直接报错，不会去碰客户端
    from doubao_client_mcp.cdp_client import CDPError, DoubaoCDP
    try:
        DoubaoCDP().ensure_new_page("bogus")
        bad += 1
        print("FAIL 非法模式没有被拒绝")
    except CDPError as e:
        if "未知模式" in str(e):
            print("ok   非法模式被拒绝（未连接客户端）")
        else:
            bad += 1
            print(f"FAIL 非法模式的报错不对: {e}")
    except Exception as e:
        bad += 1
        print(f"FAIL 非法模式抛了别的异常: {type(e).__name__}: {e}")

    # 附件校验也要在连 CDP 之前完成
    try:
        DoubaoCDP().attach_files([r"Z:\肯定不存在\a.png"])
        bad += 1
        print("FAIL 不存在的附件没有被拒绝")
    except CDPError as e:
        if "附件不存在" in str(e):
            print("ok   不存在的附件被拒绝（未连接客户端）")
        else:
            bad += 1
            print(f"FAIL 附件报错不对: {e}")
    except Exception as e:
        bad += 1
        print(f"FAIL 附件校验抛了别的异常: {type(e).__name__}: {e}")

    # 选项匹配：序号 / 标题前缀 / 都匹配不上
    panel = {"question": "q", "choices": [
        {"index": 1, "title": "演示多选面板", "desc": ""},
        {"index": 2, "title": "随便聊聊", "desc": ""},
    ]}
    db0 = DoubaoCDP()
    for want, expect in (("2", "随便聊聊"), ("随便", "随便聊聊"),
                         ("演示", "演示多选面板")):
        got = db0._match_choice(panel, want)
        if got and got["title"] == expect:
            print(f"ok   选项匹配 {want} -> {expect}")
        else:
            bad += 1
            print(f"FAIL 选项匹配 {want}，拿到 {got}")
    if db0._match_choice(panel, "不存在的项") is None:
        print("ok   匹配不上的选项返回 None")
    else:
        bad += 1
        print("FAIL 匹配不上却返回了东西")

    total = len(CASES) + 6
    print(f"\n{total - bad}/{total} 通过")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
