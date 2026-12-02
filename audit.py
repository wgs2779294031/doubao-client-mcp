# -*- coding: utf-8 -*-
"""
发布前脱敏审计

扫描会被提交的文件（按 .gitignore 的规则手动排除），
检查：个人路径、用户名、机器名、账号标识、手机号、密钥等不该进仓库的内容。

敏感词分两层：
  · 通用模式写在本文件里 —— 可以公开，不含任何个人信息
  · 个人项目名、用户名等自定义词放在 audit.words.local.txt —— 已 gitignore，不入库
  · 该文件不存在时只跑通用模式，仓库在别人机器上也能正常用
"""
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))

# 会被提交的文件（排除 .gitignore 里的）
EXCLUDE_DIRS = {"__pycache__", "_backup", ".git", ".venv", "venv", ".idea",
                "build", "dist", ".pytest_cache", ".mypy_cache"}
EXCLUDE_FILES = {
    "mcp.local.json",         # install.py 生成，含本机路径
    "audit.py",               # 本文件含正则字面量，扫描自己必然误命中
    "audit_selftest.py",      # 审计夹具，样本全为假值，故意包含可命中字符串
    "audit.words.local.txt",  # 个人敏感词表，不入库，扫它只会扫到词表本身
}

# 通用模式：(标签, 正则) —— 全部为通用规则，不含个人信息
BASE_PATTERNS = [
    ("用户名路径", re.compile(r"[A-Za-z]:\\Users\\[^\\\"'\s]+", re.I)),
    ("AgentData路径", re.compile(r"[A-Za-z]:\\AgentData\\[^\\\"'\s]+", re.I)),
    ("机器名", re.compile(r"\b(?:LAPTOP|DESKTOP|WIN)-[A-Z0-9]{4,}", re.I)),
    ("长数字", re.compile(r"\b\d{15,20}\b")),
    ("手机号", re.compile(r"\b1[3-9]\d{9}\b")),
    ("IP属地", re.compile(r"IP属地[：:]")),
    ("邮箱", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("密钥", re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[=:]\s*\S{8,}")),
]


def load_local_words():
    """读取本机自定义敏感词（每行一个，# 开头为注释）"""
    path = os.path.join(HERE, "audit.words.local.txt")
    if not os.path.exists(path):
        return []
    words = []
    for line in open(path, encoding="utf-8", errors="replace"):
        s = line.strip()
        if s and not s.startswith("#"):
            words.append(s)
    return words


LOCAL_WORDS = load_local_words()
PATTERNS = list(BASE_PATTERNS)
if LOCAL_WORDS:
    # 纯 ASCII 的词加边界，避免 "DF" 命中 "PDF"/"Word"；
    # 中文词按子串匹配，不加边界。
    _parts = []
    for w in LOCAL_WORDS:
        esc = re.escape(w)
        if re.fullmatch(r"[A-Za-z0-9_]+", w):
            _parts.append(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])")
        else:
            _parts.append(esc)
    PATTERNS.append(("自定义敏感词", re.compile("|".join(_parts))))


def iter_files():
    for root, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for fn in files:
            if fn in EXCLUDE_FILES:
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in (".pyc", ".lnk", ".bak"):
                continue
            yield os.path.join(root, fn)


def main():
    hits = 0
    scanned = 0
    for path in sorted(iter_files()):
        rel = os.path.relpath(path, HERE)
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        scanned += 1
        for lineno, line in enumerate(text.split("\n"), 1):
            for label, pat in PATTERNS:
                m = pat.search(line)
                if m:
                    hits += 1
                    print(f"[{label}] {rel}:{lineno}")
                    print(f"    {line.strip()[:160]}")
                    print(f"    命中: {m.group(0)[:80]}")
    print()
    print(f"通用模式 {len(BASE_PATTERNS)} 条，自定义词 {len(LOCAL_WORDS)} 条")
    print(f"扫描 {scanned} 个文件，命中 {hits} 处")
    if hits == 0:
        print("通过：未发现需要脱敏的内容")
    else:
        print("未通过：先处理上面的命中项再提交")
    return 0 if hits == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
