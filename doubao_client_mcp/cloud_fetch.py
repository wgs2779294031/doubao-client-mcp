# -*- coding: utf-8 -*-
"""云电脑（env="cloud"）产物取回的纯函数：提示词、答案解析、分块、落盘路径。

背景：云电脑沙箱跑在豆包云端，本地看不到它的文件系统；但同一个会话可以继续
追问，云端终端把文件内容用 base64 贴回聊天正文，本地解码还原。

2026-12-28 实测定下的口径（下面这些常量都来自实测）：

- ``base64 文件`` 默认 76 列换行的输出，模型能逐行照抄（12.4K 字符一字不差）；
  用 ``base64 -w0`` 挤成一条几万字符的长行，模型抄到一半就开始循环重复，
  所以只要默认换行的输出。
- 一条回复装不下 8 万字符（模型会说「超过单条回复的输出上限」），
  所以大文件按行切片：``base64 文件 | sed -n 'a,bp'``，一段段要。
- 模型偶尔会超量输出（同一段循环很多遍）：截取前面「应有长度」的字符即可，
  实测重复是从正确内容开头开始循环的。
- 云端沙箱闲置一段时间会被回收，隔天再追问 /tmp 下的文件就没了（No such
  file）。要取文件得趁沙箱还热，或者让任务把文件写回工作目录后立刻取。
"""
import base64
import binascii
import os
import re
import stat
import tempfile

# 一段追问让云端贴多少行 base64。
# base64 默认 76 列换行（76 字符 = 57 字节原文）；120 行 ≈ 9.2K 字符 ≈ 6.8KB 原文。
# 实测 120 行整段拿回来一字不差；Probe 里 160 行（12.4K 字符）也成功过。
CHUNK_LINES = 120
B64_LINE = 76

# 单次取回的大小上限（字节）。超过就让调用方自己想办法（压缩、拆文件），
# 别拿聊天正文硬搬几十 MB。
MAX_BYTES = 200_000

# 云电脑里工作目录的父目录（和 cloud_workdir() 拼出来的路径一致）
CLOUD_HOME = "/home/user"


class CloudFetchError(Exception):
    """取回过程中的可预期失败（文件不存在、超上限、校验不过……）"""

    def __init__(self, message, reason="", hint="", detail=None):
        super().__init__(message)
        self.reason = reason or "cloud_fetch_failed"
        self.hint = hint or ""
        self.detail = detail or {}


# ─────────────────────────── 分块规划 ───────────────────────────

def b64_len(size: int) -> int:
    """size 字节原文 base64 后有多少字符（不含换行）"""
    try:
        size = int(size)
    except Exception:
        return 0
    if size <= 0:
        return 0
    return 4 * ((size + 2) // 3)


def b64_lines(size: int) -> int:
    """base64 默认 76 列换行时总共多少行（空文件 0 行）"""
    n = b64_len(size)
    return (n + B64_LINE - 1) // B64_LINE


def plan_chunks(size: int, chunk_lines: int = CHUNK_LINES) -> list:
    """把整个 base64 输出按行切段，返回 [(起始行, 结束行), ...]，1-based 含两端。

    空文件返回 []。行号口径和 ``sed -n 'a,bp'`` 一致。
    """
    total = b64_lines(size)
    step = max(1, int(chunk_lines))
    out = []
    start = 1
    while start <= total:
        end = min(total, start + step - 1)
        out.append((start, end))
        start = end + 1
    return out


def expected_chars(size: int, first: int, last: int) -> int:
    """第 first..last 行（1-based 含两端）base64 文本一共多少字符（不含换行）"""
    n = b64_len(size)
    if n <= 0 or last < 1 or first > last:
        return 0
    total = (n + B64_LINE - 1) // B64_LINE
    last = min(last, total)
    first = max(1, first)
    return min(n, last * B64_LINE) - min(n, (first - 1) * B64_LINE)


# ─────────────────────────── 提示词 ───────────────────────────

def _sq(path: str) -> str:
    """云端是 sh，路径用单引号包一层（里面的单引号转义成 '\\''）"""
    return "'" + str(path).replace("'", "'\\''") + "'"


# 双下划线包围的标识会被 Markdown 当成加粗，读取 innerText 时两端消失。
LIST_END = "DOUBAO_LIST_COMPLETE_V1"


def list_prompt(dirpath: str) -> str:
    """列目录：find -printf 输出「大小 路径」每行一条"""
    return ("在云端终端执行 find %s -type f -printf '%%s %%p\\n' && echo %s，"
            "把命令输出原样贴出来，包括最后一行，不要加任何解释。"
            % (_sq(dirpath), LIST_END))


def meta_prompt(path: str) -> str:
    """问文件大小 + sha256（校验用），两条命令一次问完"""
    return ("在云端终端执行：wc -c %s; sha256sum %s。"
            "把两条命令的输出原样贴出来，不要加任何解释。" % (_sq(path), _sq(path)))


def chunk_prompt(path: str, first: int, last: int) -> str:
    """按行切片要一段 base64"""
    return ("在云端终端执行 base64 %s | sed -n '%d,%dp'，"
            "把命令输出原样贴出来，不要加任何解释。" % (_sq(path), int(first), int(last)))


# ─────────────────────────── 答案解析 ───────────────────────────

_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*\s*\n?(.*?)```", re.S)
_B64_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_SHA_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_SHA_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})(?:\s|$)")
_SIZE_LINE_RE = re.compile(r"^\s*([0-9]{1,20})(?:\s|$)")
_LIST_LINE_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")
_NOT_FOUND_WORDS = ("No such file", "没有那个文件", "不存在", "cannot access",
                    "cannot stat", "cannot open", "Command not found", "command not found")


def output_lines(answer):
    """The desktop can render the code language as a separate first line."""
    lines = (answer or "").strip().splitlines()
    if lines and lines[0].strip().lower() in ("plaintext", "base64", "shell", "text", "bash", "sh", "txt"):
        return lines[1:]
    return lines


def extract_b64_answer(answer: str, want_chars: int = 0) -> str:
    """从回复正文里抠出 base64 文本（去掉换行/空白）。

    - 有 ``` 代码块就取代码块内容；
    - 没有就只保留「整行都是 base64 字符」的行（模型有时会在末尾粘
      ``</output>`` 之类的尾巴，或夹一句解释，那些行丢弃）；
    - want_chars > 0 且抄多了 → 截取前 want_chars 个字符（实测重复是从
      正确内容开头开始循环的）。
    抠不出东西返回 ""。返回值可能不足 want_chars、也可能正好，由调用方判断。
    """
    raw = answer or ""
    m = _FENCE_RE.search(raw)
    if m:
        tok = re.sub(r"\s+", "", m.group(1))
        tok = re.sub(r"[^A-Za-z0-9+/=]", "", tok)
    else:
        good = []
        # A real base64 line can coincidentally spell e.g. "text". Prefer
        # the raw data when it is already the exact expected length.
        compact = re.sub(r"\s+", "", raw)
        if want_chars and len(compact) == want_chars and _B64_LINE_RE.fullmatch(compact):
            return compact
        for ln in output_lines(raw):
            s = re.sub(r"\s+", "", ln)
            if s and _B64_LINE_RE.match(s) and len(s) >= 4:
                good.append(s)
        tok = "".join(good)
    if want_chars and len(tok) > want_chars:
        tok = tok[:want_chars]
    return tok


def decode_b64(tok: str) -> bytes:
    """严格解 base64（不合法直接抛 CloudFetchError）"""
    s = re.sub(r"\s+", "", tok or "")
    if not s:
        raise CloudFetchError("没拿到 base64 内容", reason="empty_answer")
    # 万一少了尾部 padding，补上再试（不影响正确内容）
    if len(s) % 4:
        s2 = s + "=" * (4 - len(s) % 4)
        try:
            return base64.b64decode(s2, validate=True)
        except (binascii.Error, ValueError):
            pass
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as e:
        raise CloudFetchError("base64 解不开：%s" % e, reason="bad_b64")


def parse_meta(answer: str) -> dict:
    """优先读取 wc、sha256sum 的首列。路径和文件名不能充当元数据。"""
    sha = size = None
    fallback = []
    for line in (answer or "").splitlines():
        digest = _SHA_LINE_RE.match(line)
        count = _SIZE_LINE_RE.match(line)
        if digest and sha is None:
            sha = digest.group(1).lower()
        if count and size is None:
            size = int(count.group(1))
        # Keep labels and Markdown cells for non-verbatim replies. Exclude paths,
        # even when a filename contains spaces, a byte count or a 64-hex stem.
        if digest or (count and not re.match(r"\s*(?:字节|bytes?\b|sha-?256\b)", line[count.end():], re.I)):
            continue
        for field in line.split("|"):
            if "/" not in field and "\\" not in field:
                fallback.append(field.strip())
    text = "\n".join(fallback)
    if sha is None:
        match = _SHA_RE.search(text)
        if match:
            sha = match.group(1).lower()
    if size is None:
        match = re.search(r"(?<!\d)(\d{1,12})\s*(?:字节|bytes?)", text, re.I)
        if match:
            size = int(match.group(1))
    return {"size": size, "sha256": sha}


def parse_list_output(answer: str) -> list:
    """解析 find -printf '%s %p\\n' 的输出 → [{"size": int, "path": str}, ...]"""
    out = []
    for ln in (answer or "").splitlines():
        mm = _LIST_LINE_RE.match(ln)
        if not mm:
            continue
        size = int(mm.group(1))
        path = mm.group(2).strip()
        if not path.startswith("/") and not path.startswith("~"):
            continue
        out.append({"size": size, "path": path})
    return out


def looks_not_found(answer: str) -> bool:
    """回复里有没有「文件不存在」的味道"""
    t = answer or ""
    return any(w in t for w in _NOT_FOUND_WORDS)


# ─────────────────────────── 路径 ───────────────────────────

def resolve_cloud_path(path: str, workdir: str) -> str:
    """把用户给的路径规整成云端绝对路径：相对路径按云电脑工作目录拼，~ 展开"""
    p = (path or "").strip()
    if not p:
        return ""
    p = p.replace("\\", "/")
    if p == "~":
        return CLOUD_HOME
    if p.startswith("~/"):
        return CLOUD_HOME + p[1:]
    if p.startswith("/"):
        return p
    base = (workdir or "").rstrip("/")
    if not base:
        return p
    while p.startswith("./"):
        p = p[2:]
    return base + "/" + p.lstrip("/")


def _component(value, fallback):
    # Windows 设备名、盘符、备用数据流和尾部空格都不能当普通文件名。
    value = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", value).rstrip(" .") or fallback
    if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]",
                    value.split(".")[0].rstrip(), re.I):
        value = "_" + value
    return value


def local_save_path(conversation_id: str, cloud_path: str, dest: str = "") -> str:
    """本地落盘路径。

    默认 ``~/Doubao/cloud/<会话ID>/<文件名>``（和本地会话产物目录
    ``~/Doubao/chats/日期/`` 分开，免得被本地产物扫描当成会话产物）；
    给了 dest 就当目录用。
    """
    name = _component(str(cloud_path or "").rstrip("/").split("/")[-1], "cloud_file")
    if dest:
        root = os.path.expanduser(str(dest))
    else:
        root = os.path.join(os.path.expanduser("~"), "Doubao", "cloud",
                            _component(str(conversation_id or ""), "unknown"))
    return os.path.join(root, name)


def _already_saved(path, data):
    """Reuse an unchanged partial batch output. Never follow a link to compare data."""
    try:
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != len(data)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        with open(path, "rb") as source:
            return os.path.samestat(info, os.fstat(source.fileno())) and source.read(len(data) + 1) == data
    except OSError:
        return False


def save_unique(path, data, *, reuse_identical=False, exact=False):
    """在目标目录中完成写入后原子发布，同名时换名重试，不替换已有文件。"""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    if reuse_identical and not exact and _already_saved(path, data):
        return path
    stem, ext = os.path.splitext(path)
    tmp = tempfile.NamedTemporaryFile(dir=parent, suffix=".part", delete=False)
    moved = False
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        index = 0
        while True:
            target = path if not index else "%s (%d)%s" % (stem, index, ext)
            try:
                if os.name == "nt":
                    os.rename(tmp.name, target)  # Windows rename 遇到已存在的目标会失败
                    moved = True
                else:
                    os.link(tmp.name, target)
                return target
            except FileExistsError:
                if exact:
                    raise
                if reuse_identical and _already_saved(target, data):
                    return target
                index += 1
    finally:
        if not moved:
            try:
                os.unlink(tmp.name)
            except FileNotFoundError:
                pass
