# -*- coding: utf-8 -*-
"""云电脑产物取回的纯函数测试（不需要客户端）。

覆盖：分块规划（行数与字符数）、base64 抠取/解码、wc -c+sha256sum 解析、
find 列表解析、路径规整、本地落盘路径、提示词。
"""
import base64
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from doubao_client_mcp.cloud_fetch import (  # noqa: E402
    CloudFetchError, b64_len, b64_lines, plan_chunks, expected_chars,
    extract_b64_answer, decode_b64, parse_meta, parse_list_output,
    looks_not_found, resolve_cloud_path, local_save_path,
    list_prompt, meta_prompt, chunk_prompt, CHUNK_LINES, B64_LINE,
)

CASES = []


def case(name, got, want):
    CASES.append((name, got, want))


def raises(fn, exc=Exception):
    try:
        fn()
        return False
    except exc:
        return True
    except Exception:
        return False


def main():
    # ── 分块规划 ──
    case("b64_len 0", b64_len(0), 0)
    case("b64_len 1", b64_len(1), 4)
    case("b64_len 3", b64_len(3), 4)
    case("b64_len 10", b64_len(10), 16)
    case("b64_len 59800", b64_len(59800), 79736)
    case("b64_lines 0", b64_lines(0), 0)
    case("b64_lines 16 字符 → 1 行", b64_lines(10), 1)
    case("b64_lines 76 字符整行", b64_lines(57), 1)
    case("b64_lines 77 字符 → 2 行", b64_lines(58), 2)
    case("b64_lines 59800 → 1050 行", b64_lines(59800), 1050)

    case("plan_chunks 空文件", plan_chunks(0), [])
    ch = plan_chunks(59800)
    case("59800 → 9 段", len(ch), 9)
    case("第一段 (1,120)", ch[0], (1, 120))
    case("最后一段 (961,1050)", ch[-1], (961, 1050))
    case("段与段首尾衔接", all(ch[i][1] + 1 == ch[i + 1][0] for i in range(len(ch) - 1)), True)
    case("expected_chars 第一段 9120", expected_chars(59800, 1, 120), 9120)
    case("expected_chars 末段 6776", expected_chars(59800, 961, 1050), 6776)
    case("expected_chars 小数 16", expected_chars(10, 1, 1), 16)
    case("expected_chars 段总和 == 总长",
         sum(expected_chars(59800, a, b) for a, b in ch), b64_len(59800))
    ok = True
    for size in (1, 2, 3, 10, 57, 58, 500, 6840, 6841, 10000, 59800, 123456, 200000):
        cs = plan_chunks(size)
        if not cs or sum(expected_chars(size, a, b) for a, b in cs) != b64_len(size):
            ok = False
            break
    case("各种大小 段总和 == b64_len", ok, True)
    case("自定义段行数 works", plan_chunks(59800, chunk_lines=160)[:1], [(1, 160)])
    case("chunk_lines 非法值不炸", plan_chunks(100, chunk_lines=0), plan_chunks(100, chunk_lines=1))

    # ── base64 抠取 ──
    raw = b"hello-v116"
    b64 = base64.b64encode(raw).decode()
    case("纯 base64 回复", extract_b64_answer(b64, 16), b64)
    for language in ("plaintext", "PlainText", "text", "base64", "bash", "shell"):
        case("界面代码标签 " + language, extract_b64_answer(language + "\n" + b64 + "\n", 16), b64)
    case("只出现标签时继续等", extract_b64_answer("plaintext\n", 4), "")
    case("刚好是数据的首行", extract_b64_answer("text\nAAAA", 8), "textAAAA")
    case("刚好是数据的单行", extract_b64_answer("text", 4), "text")
    case("带换行的 base64 回复",
         extract_b64_answer("aGVsbG8t\n djExNg==\n", 16), b64)
    case("代码块里的 base64",
         extract_b64_answer("结果如下：\n```\n%s\n```\n" % b64, 16), b64)
    case("中文解释混排只留 base64 行",
         extract_b64_answer("base64 输出：\n%s\n以上。" % b64, 16), b64)
    case("尾巴粘了 </output> 的行不吞",
         extract_b64_answer("aGVsbG8tdjEx\nTmZ8</output>", 0), "aGVsbG8tdjEx")
    case("抄多了截前 want 个字符",
         extract_b64_answer(b64 * 5, 16), b64)
    case("没东西返回空串", extract_b64_answer("我不知道", 16), "")
    case("空输入", extract_b64_answer("", 0), "")

    # ── 解码 ──
    case("decode 正常", decode_b64(b64), raw)
    case("decode 带空白", decode_b64(" " + b64[:4] + "\n" + b64[4:] + " "), raw)
    case("decode 坏了抛 CloudFetchError", raises(lambda: decode_b64("!!!!"), CloudFetchError), True)
    case("decode 空抛 CloudFetchError", raises(lambda: decode_b64(""), CloudFetchError), True)

    # ── 模拟一整轮往返：分块 → 各自抠出来 → 拼起来解码 → sha 对得上 ──
    data = bytes((i * 37 + i // 3) % 256 for i in range(9876))
    lines = base64.encodebytes(data).decode().splitlines()
    want_len = b64_len(len(data))
    parts = []
    pos = 0
    for first, last in plan_chunks(len(data)):
        seg = "\n".join(lines[first - 1:last])
        # 模拟模型抄多了（重复 3 遍）
        ans = seg + "\n" + seg + "\n" + seg
        want = expected_chars(len(data), first, last)
        tok = extract_b64_answer(ans, want)
        case("第 %d 段长度对得上" % first, len(tok), want)
        parts.append(tok)
    joined = "".join(parts)
    case("拼接总长 == b64_len", len(joined), want_len)
    back = decode_b64(joined)
    case("还原字节一致", back == data, True)
    case("sha256 一致", hashlib.sha256(back).hexdigest(), hashlib.sha256(data).hexdigest())

    # ── parse_meta ──
    sha = "b10c6588a977d6ffc021e3b660bf89d7bcd3f24e044525b415f23af23238f815"
    m = parse_meta("59800 /tmp/v116/huge.txt\n%s  /tmp/v116/huge.txt" % sha)
    case("meta: size", m["size"], 59800)
    case("meta: sha", m["sha256"], sha)
    m = parse_meta("文件大小 59800 字节\nsha256 是 %s" % sha.upper())
    case("meta 中文兜底 size", m["size"], 59800)
    case("meta 大写 sha 转小写", m["sha256"], sha)
    m = parse_meta("wc: '/tmp/x': No such file or directory")
    case("meta 没文件 → None", (m["size"], m["sha256"]), (None, None))

    stem = "a" * 64
    target = "/tmp/42 bytes/%s.txt" % stem
    m = parse_meta("19 %s\n%s  %s" % (target, sha, target))
    case("meta 文件名含散列不影响校验", m, dict(size=19, sha256=sha))
    case("meta 仅有 wc 不把文件名当散列", parse_meta("19 " + target), dict(size=19, sha256=None))
    case("meta 仅有 sha 不把目录名当大小", parse_meta(sha + "  " + target), dict(size=None, sha256=sha))
    case("meta 文件缺失时路径中的数字无效", parse_meta("wc: " + target + ": No such file"),
         dict(size=None, sha256=None))
    case("meta 纯数字散列不算大小", parse_meta("7" * 64 + "  /tmp/x\n0 /tmp/x"),
         dict(size=0, sha256="7" * 64))
    case("meta 表格路径与标签分列", parse_meta("| %s | 23 bytes | %s |" % (target, sha)),
         dict(size=23, sha256=sha))
    case("meta 相对文件名不算散列", parse_meta("19 " + stem + ".txt"), dict(size=19, sha256=None))
    case("meta 相对文件名不算大小", parse_meta(sha + "  42 bytes.txt"), dict(size=None, sha256=sha))
    case("meta 单行标签", parse_meta("42 bytes, SHA256: " + sha), dict(size=42, sha256=sha))
    case("meta 超长数字不抛错", parse_meta("9" * 5000 + " /tmp/x"), dict(size=None, sha256=None))

    # ── parse_list_output ──
    fl = parse_list_output("9200 /tmp/v115/big.txt\n10 /tmp/v115/small.txt\n")
    case("list 条数", len(fl), 2)
    case("list 第一条", fl[0], {"size": 9200, "path": "/tmp/v115/big.txt"})
    case("list 跳过说明行", parse_list_output("共 2 个文件：\n10 /a/b.txt\n(完)"), [{"size": 10, "path": "/a/b.txt"}])
    case("list 空", parse_list_output("No such file"), [])

    # ── looks_not_found ──
    case("not_found 识别英文", looks_not_found("wc: /tmp/x: No such file or directory"), True)
    case("not_found 识别中文", looks_not_found("该文件不存在"), True)
    case("正常输出不算 not_found", looks_not_found("59800 /tmp/x"), False)

    # ── 路径 ──
    wd = "/home/user/Doubao/chats/123"
    case("相对路径拼工作目录", resolve_cloud_path("out/a.md", wd), wd + "/out/a.md")
    case("绝对路径原样", resolve_cloud_path("/tmp/v116/a.txt", wd), "/tmp/v116/a.txt")
    case("~/ 展开", resolve_cloud_path("~/x.txt", wd), "/home/user/x.txt")
    case("./ 去掉", resolve_cloud_path("./a.txt", wd), wd + "/a.txt")
    case("空路径仍空", resolve_cloud_path("  ", wd), "")
    case("反斜杠也认", resolve_cloud_path("out\\a.txt", wd), wd + "/out/a.txt")

    # ── 本地落盘路径 ──
    p = local_save_path("1234567890123", "/tmp/v116/report.md", "")
    case("默认落点", p, os.path.join(os.path.expanduser("~"), "Doubao", "cloud",
                                     "1234567890123", "report.md"))
    p = local_save_path("123", "/tmp/v116/report.md", r"D:\some\dir")
    case("dest 指定目录", p, os.path.join(r"D:\some\dir", "report.md"))
    case("只取文件名", os.path.basename(local_save_path("1", "/a/b/c.PNG", "")), "c.PNG")

    # ── 提示词 ──
    q = list_prompt("/tmp/v116")
    case("list 提示词含 find 命令", "find '/tmp/v116' -type f -printf '%s %p\\n'" in q, True)
    q = meta_prompt("/tmp/a b.txt")
    case("meta 提示词含 wc -c 和 sha256sum",
         "wc -c '/tmp/a b.txt'" in q and "sha256sum '/tmp/a b.txt'" in q, True)
    q = chunk_prompt("/tmp/x.txt", 1, 120)
    case("chunk 提示词含 sed 行段", "base64 '/tmp/x.txt' | sed -n '1,120p'" in q, True)
    q = chunk_prompt("/tmp/it's.txt", 1, 2)
    case("chunk 提示词路径单引号转义", "base64 '/tmp/it'\\''s.txt'" in q, True)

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
