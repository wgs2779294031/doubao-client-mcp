# -*- coding: utf-8 -*-
"""
豆包 MCP Server

把豆包客户端的对话能力封装成 MCP 工具，供任意支持 MCP 的智能体调用。

设计要点：
  - 只走客户端 CDP，不构造 HTTP 请求（网页接口被平台风控拒绝）
  - 保留本地文件读取能力（这是客户端独有优势）
  - 无第三方 MCP 依赖，手写 JSON-RPC over stdio，零安装成本

工具清单：
  doubao_ask(question, timeout, conversation_id)  提问（可指定会话继续聊）
  doubao_ask_file(question, path)        带本地路径提问（豆包自己去读文件）
  doubao_cloud_get(conversation_id, path) 取回云电脑会话里的产物文件（base64 贴回正文）
  doubao_conversations(limit, keyword)   列出侧边栏会话（拿 conversation_id）
  doubao_conversation()                  当前正在哪个会话
  doubao_models()                        列出可选模型
  doubao_wait(conversation_id, timeout)  等一个还在跑的任务收尾
  doubao_status()                        检查可用性
  doubao_launch()                        启动客户端（带 CDP 端口）

用法：
  python server.py              # 启动 MCP stdio 服务
  python server.py --list-tools # 列出工具 schema
  python server.py --call doubao_ask --args '{"question":"你好"}'
"""
import sys
import os
import json
import time
import hashlib
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor

# stdio 必须固定 UTF-8：Windows 上按区域设置可能退化成 GBK，
# 豆包的回复里带 emoji 或生僻符号时会直接 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from .cdp_client import (DoubaoCDP, CDPError, CancelledError, StillRunning,
                         NeedsChoice, BlockedDialog, DEFAULT_CDP_PORT, CLIENT_EXE,
                         cloud_workdir)
from .cloud_fetch import (CloudFetchError, MAX_BYTES, list_prompt, meta_prompt,
                          chunk_prompt, extract_b64_answer, decode_b64, parse_meta,
                          parse_list_output, looks_not_found, resolve_cloud_path,
                          local_save_path, plan_chunks, expected_chars)

SERVER_VERSION = "1.15.0"

# 本服务真实支持的协议版本，从新到旧。握手时：客户端报的版本在表里就回它，
# 不在表里就回我们的最高版本，由客户端决定要不要继续——不能把客户端的版本原样抄回去。
SUPPORTED_PROTOCOLS = ["2026-07-28", "2025-11-25", "2025-06-18", "2024-11-05"]
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]


def negotiate_protocol(want: str) -> str:
    """握手版本协商：客户端报的版本我们支持就回它，否则回我们的最高版本。

    规范要求服务端回自己支持的版本，由客户端决定继续还是断开；
    把客户端的版本原样抄回去等于虚报能力。
    """
    want = (want or "").strip()
    return want if want in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL


# ─────────────────────────── 工具定义 ───────────────────────────

TOOLS = [
    {
        "name": "doubao_ask",
        "description": (
            "向豆包客户端提问并获取回答。豆包拥有联网检索、文件处理、"
            "图片视频生成、操作浏览器与桌面软件等能力，"
            "适合处理需要多步执行或需要访问本机的复杂任务。"
            "传 conversation_id 可在指定会话里继续提问（保留该会话上下文），"
            "不传则新建一个会话；返回值会带上本次所在的 conversation_id，"
            "下一轮把它传回来即可连续对话。"
            "mode 决定新建哪种会话：默认 work（工作模式/办公任务，能读写本地文件、"
            "跑多步任务、产出文档），chat 是普通对话。既有会话的类型是自带的，"
            "传了 conversation_id 时 mode 被忽略。"
            "协议层已改为并发处理：本工具跑着的时候，其他请求照常响应；"
            "但豆包窗口只有一个，多个 ask 会排队执行。"
            "客户端发 notifications/cancelled 可中止等待（返回 -32800），"
            "已经发出去的那条消息不会撤回。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "要问豆包的问题或任务描述"
                },
                "conversation_id": {
                    "type": "string",
                    "description": (
                        "可选。目标会话 ID（形如 384xxxxxxxxxxxxxx）。"
                        "给了会先切换到该会话再提问；不传就发在当前会话。"
                        "ID 可从 doubao_conversations 或上一次 doubao_ask 的返回值里拿。"
                    )
                },
                "mode": {
                    "type": "string",
                    "enum": ["work", "chat"],
                    "description": (
                        "新建会话的模式，默认 work（工作模式/办公任务，"
                        "能读写本机文件、跑多步任务、产出文档）。"
                        "chat 是普通对话。传了 conversation_id 时忽略。"
                    ),
                    "default": "work"
                },
                "model": {
                    "type": "string",
                    "description": (
                        "可选，模型名，支持前缀匹配，例如「豆包 2.1 Pro」"
                        "「DeepSeek V4.1 Flash」「Kimi K3.1 Pro」「自动」。"
                        "先调 doubao_models 拿可选列表；选不中会明确报错，不会静默用别的模型。"
                        "不传就跟随客户端当前设置。"
                    )
                },
                "project": {
                    "type": "string",
                    "description": (
                        "可选，把这条任务归到哪个项目下（侧边栏那套项目分组，按名字前缀匹配）。"
                        "只在新建时有效，传了 conversation_id 就忽略。"
                    )
                },
                "restore": {
                    "type": "boolean",
                    "description": (
                        "可选，跑完把界面切回调用前的那个会话（默认 false）。"
                        "工作模式会新开会话并占住窗口，开着这个不打扰正在看的东西。"
                    ),
                    "default": False
                },
                "env": {
                    "type": "string",
                    "description": (
                        "可选，执行环境：local（本地电脑，默认）/ cloud（云电脑）/ 设备名。"
                        "只在新建时有效。切云电脑要等实例起来，会比较慢。"
                    )
                },
                "permission": {
                    "type": "string",
                    "description": (
                        "可选，文件与联网权限档位：ask（始终询问）/ auto（按需确认）/ "
                        "all（全部允许）。只在新建时有效。不给就跟随客户端上次的选择。"
                    )
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选，本地文件绝对路径列表。发送前先作为附件塞进输入框"
                        "（图片、PDF、Word、Excel、代码等，格式以客户端接受列表为准）。"
                        "和 ask_file 的区别：这是真的把文件发进对话，"
                        "ask_file 只是把路径写进问题里让豆包自己去读。"
                    )
                },
                "timeout": {
                    "type": "integer",
                    "description": "最长等待秒数，默认 300，复杂任务建议 600",
                    "default": 300
                }
            },
            "required": ["question"]
        }
    },
    {
        "name": "doubao_ask_file",
        "description": (
            "让豆包读取指定的本地文件或目录后回答问题。"
            "豆包运行在本机，可以直接访问文件系统——"
            "传一个路径给它，它会自己去读。"
            "支持目录（会列出并逐个分析）和单个文件。"
            "读目录/分析图片实测 3–5 分钟，接入方仍需放宽单次请求超时；"
            "但这期间其他工具调用不再被堵住，也可以用取消通知中止等待。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "关于该文件/目录要问什么"
                },
                "path": {
                    "type": "string",
                    "description": "本地绝对路径，文件或目录均可"
                },
                "timeout": {
                    "type": "integer",
                    "description": "最长等待秒数，默认 600",
                    "default": 600
                }
            },
            "required": ["question", "path"]
        }
    },
    {
        "name": "doubao_cloud_get",
        "description": (
            "把云电脑（env=\"cloud\"）会话里的产物文件取回本地。"
            "云电脑沙箱在云端，本机看不到它的文件系统；本工具在同一个会话里追问云端终端，"
            "让它用 base64 把文件内容贴回正文，本地解码、校验 sha256 后保存。"
            "path 不传（或以 / 结尾）时先列出云端目录里的文件（大小+路径）；"
            "传了文件路径就取回该文件（绝对路径，或相对云电脑工作目录的路径）。"
            "默认保存到 ~/Doubao/cloud/<会话ID>/<文件名>，可用 dest 指定目录。"
            "小文件一条追问就够（约 15~60 秒）；大文件按 120 行一段逐段要"
            "（每段约 6.8KB、约 1.5~2 分钟；59.8KB 实测 9 段共约 16 分钟），越大越慢。"
            "注意：云端沙箱闲置一段时间会被回收，隔太久再取文件会 not_found；"
            "会话必须还是云电脑环境（界面胶囊显示「云电脑」）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "云电脑会话 ID；不传就用当前打开的会话（需要它也是云电脑会话）"
                },
                "path": {
                    "type": "string",
                    "description": "要取回的云端文件路径；不传或传目录（以 / 结尾）则列出云端目录里的文件"
                },
                "dest": {
                    "type": "string",
                    "description": "可选，本地保存目录；默认 ~/Doubao/cloud/<会话ID>/"
                },
                "timeout": {
                    "type": "integer",
                    "description": "每一条追问最多等多少秒，默认 240",
                    "default": 240
                },
                "max_bytes": {
                    "type": "integer",
                    "description": "可取回的文件大小上限（字节），默认 200000",
                    "default": 200000
                }
            }
        }
    },
    {
        "name": "doubao_conversations",
        "description": (
            "列出豆包客户端侧边栏里的历史会话（标题 + conversation_id）。"
            "用于找到要接续的那个会话，把返回的 conversation_id 传给 doubao_ask 即可"
            "在原会话里继续提问。只读操作，不会切换界面。"
            "注意：只覆盖侧边栏已加载的会话，不保证包含账号下的全部历史。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多返回多少条，默认 20",
                    "default": 20
                },
                "keyword": {
                    "type": "string",
                    "description": "可选，按标题关键词过滤"
                }
            }
        }
    },
    {
        "name": "doubao_conversation",
        "description": (
            "查询豆包客户端当前打开的是哪个会话，返回 conversation_id 与标题。"
            "只读，用于确认当前上下文，或拿到正在看的会话 ID 以便后续复用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "doubao_messages",
        "description": (
            "导出会话的历史正文：用户问了什么、助手答了什么，按时间顺序返回。"
            "只读，不发消息。默认取最近 30 条，传 conversation_id 可导别的会话。"
            "长会话是虚拟列表，会滚动扫描把历史读全；滚远被客户端卸载正文的老消息，"
            "从页面数据里取回原文。每条带 role（user/assistant）、text、message_id。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "可选，要导出哪个会话；不传就导当前打开的"
                },
                "limit": {
                    "type": "integer",
                    "description": "取最近多少条，默认 30，传 0 表示全量导出"
                },
                "max_chars": {
                    "type": "integer",
                    "description": "单条正文最多保留多少字，默认 4000，0 表示不截断"
                }
            }
        }
    },
    {
        "name": "doubao_library",
        "description": (
            "读豆包客户端的功能页清单：工作台（workbench）/ 技能（skill）/ 插件（plugin）/ 工作伙伴（partner）。"
            "返回名字、所属分类、简介和「已使用 X 万次」这类元信息。只读，不发消息，读完自动切回原页面。"
            "列表是懒加载 + 滚动加载的，会滚动扫全再返回。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["workbench", "skill", "plugin", "partner"],
                    "description": "要看哪一类，默认 workbench",
                    "default": "workbench"
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回多少条，默认 30，传 0 返回全部",
                    "default": 30
                },
                "keyword": {
                    "type": "string",
                    "description": "可选，按名字/简介/分类关键词过滤"
                },
                "restore": {
                    "type": "boolean",
                    "description": "读完是否切回原页面，默认 true",
                    "default": True
                }
            }
        }
    },
    {
        "name": "doubao_models",
        "description": (
            "列出豆包客户端模型菜单里的可选模型（含价格倍率标签）。"
            "用于确认要传给 doubao_ask 的 model 名字。会短暂打开再关闭菜单，不发消息。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "doubao_choose",
        "description": (
            "工作模式反问澄清、弹出选项面板时，选一个继续。doubao_ask 返回 "
            "status=awaiting_choice 时用它：choice 可传序号（1/2/3）或选项标题前缀。"
            "选完自动等任务跑完，返回 answer 和 artifacts。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "choice": {
                    "type": "string",
                    "description": "选项序号（如 \"2\"）或标题前缀（如 \"随便聊聊\"）；"
                                   "都对不上时当成「自定义描述」自由输入"
                },
                "choices": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选，整套问卷一次答完：每项对应一次面板，多选写 \"1,3\"。"
                        "给了这个就忽略 choice。"
                    )
                },
                "timeout": {
                    "type": "integer",
                    "description": "选完之后最多等多少秒，默认 300",
                    "default": 300
                }
            }
        }
    },
    {
        "name": "doubao_wait",
        "description": (
            "等一个还在跑的任务收尾，不发新消息。doubao_ask 返回 status=running 时，"
            "用它带着 conversation_id 接着等；跑完返回 answer 和 artifacts。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "要等的会话 ID；不传就等当前打开的会话"
                },
                "timeout": {
                    "type": "integer",
                    "description": "最多等多少秒，默认 600",
                    "default": 600
                }
            }
        }
    },
    {
        "name": "doubao_status",
        "description": ("检查豆包客户端是否可调用（CDP 端口、登录态、输入框是否就绪），"
                        "并自检关键界面节点在不在、现在有没有弹窗/选项面板挡路"),
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "doubao_launch",
        "description": (
            "启动豆包客户端并开启 CDP 调试端口。"
            "如果 doubao_status 显示不可用，可先调用此工具。"
            "注意：若客户端已在运行但没开 CDP，需要先手动关闭再调用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port": {
                    "type": "integer",
                    "description": "CDP 端口，默认 9222",
                    "default": 9222
                }
            }
        }
    },
]


# ─────────────────────────── 工具实现 ───────────────────────────

def _shot_note() -> dict:
    """出错时顺手抓一张现场截图，返回 {"screenshot": 路径}；抓不到就返回 {}。

    失败原因很多时候光看 error 文案看不出来（比如页面卡在某个动画、
    输入框被别的浮层盖住），有张图能省掉一轮来回问。
    截图默认落在系统临时目录 doubao-mcp-shots/ 下，可用环境变量
    DOUBAO_MCP_SHOT_DIR 改位置。
    """
    try:
        with DoubaoCDP() as db:
            return {"screenshot": db.screenshot()}
    except Exception:
        return {}


def tool_doubao_ask(question: str, timeout: int = 300,
                    conversation_id: str = "", cancel=None,
                    mode: str = "work", model: str = "", files=None,
                    env: str = "", permission: str = "", project: str = "",
                    restore: bool = False) -> dict:
    prog = _current_progress()

    def on_progress(state):
        if prog:
            msg = (state or {}).get("timer") or (state or {}).get("phase") or ""
            if not msg:
                msg = "已等 %d 秒，豆包仍在处理" % int(time.time() - prog.started)
            prog.update(message=msg)
    try:
        with DoubaoCDP() as db:
            prev = ""
            if restore and not conversation_id:
                try:
                    prev = (db.current_conversation() or {}).get("conversation_id") or ""
                except Exception:
                    prev = ""
            # 先把「我收到了」发出去，别让调用方干等 2 分钟一点动静都没有
            if prog:
                prog.update(0, "已收到，正在往豆包输入框里发")
            try:
                ans = db.ask(question, timeout=timeout,
                             conversation_id=(conversation_id or None),
                             cancel_check=cancel,
                             mode=(None if conversation_id else mode),
                             model=(model or None),
                             files=files or None,
                             env=(env or None),
                             permission=(permission or None),
                             project=(project or None),
                             on_progress=on_progress)
                conv = db.current_conversation()
                arts = getattr(db, "last_artifacts", []) or []
                atts = getattr(db, "last_attachments", None)
                env_now = getattr(db, "last_env", None)
                perm_now = getattr(db, "last_permission", None)
                proj_now = getattr(db, "last_project", None)
            finally:
                # 任务跑完把窗口还给用户，别把人晾在新会话说
                if prev:
                    try:
                        db.open_conversation(prev)
                    except Exception:
                        pass
        dirs = {os.path.dirname(a["path"]) for a in arts}
        env_text = (env_now or {}).get("env") if isinstance(env_now, dict) else (env_now or "")
        cloud = "云电脑" in (env_text or "")
        cwd = cloud_workdir(conv.get("conversation_id") or "") if cloud else ""
        note = None
        if cloud and not arts:
            note = ("云电脑环境：本工具只回传本地文件，云端产物在 %s；"
                    "用 doubao_cloud_get(conversation_id=..., path=...) 取回"
                    "（不传 path 会先列出云端目录里的文件）" % (cwd or "云端工作目录"))
        elif not ans and arts:
            note = "工作模式这轮没有聊天正文，结果就在 artifacts 里"
        elif not ans and not arts:
            note = "没取到正文，也没发现新文件；可以 doubao_wait 再看一眼"
        return {
            "ok": True,
            "status": "done",
            "answer": ans,
            "note": note,
            "mode": mode if not conversation_id else None,
            "model": model or None,
            "env": env_now,
            "permission": perm_now,
            "project": proj_now,
            "attachments": atts,
            "conversation_id": conv.get("conversation_id"),
            "conversation_title": conv.get("title"),
            "artifacts": arts,
            "artifact_dir": dirs.pop() if len(dirs) == 1 else None,
            "cloud_workdir": cwd or None,
        }
    except CancelledError:
        raise
    except NeedsChoice as e:
        # 它反问澄清了：把选项原样交出去，让调用方（或用户）决定，不替它猜
        return {
            "ok": False,
            "status": "awaiting_choice",
            "error": str(e),
            "question": e.question,
            "choices": e.choices,
            "multi": e.multi,
            "step": e.step,
            "conversation_id": e.conversation_id,
            "hint": ("这是多选题，choice 用逗号分隔，如 \"1,3\"；"
                     "用 doubao_choose 选，任务会接着跑" if e.multi else
                     "用 doubao_choose(choice=序号或标题) 选一个，任务会接着跑"),
        }
    except BlockedDialog as e:
        # 界面上有弹窗挡着：别让调用方以为还在跑，直接把弹窗内容交回去
        return {
            "ok": False,
            "status": "blocked",
            "error": str(e),
            "dialog": e.dialog,
            "conversation_id": e.conversation_id,
            "hint": "豆包界面上弹了对话框，没人点掉任务就没法继续。"
                    "去客户端窗口把它处理掉，再 doubao_wait(conversation_id=...) 接着等",
        }
    except StillRunning as e:
        # 工作模式跑长任务是常态，超时不该是「失败」：
        # 把进度、已落盘产物、会话 ID 都交出去，让调用方接着等
        return {
            "ok": False,
            "status": "running",
            "error": str(e),
            "progress": e.progress,
            "artifacts": e.artifacts,
            "artifact_dir": (os.path.dirname(e.artifacts[0]["path"])
                             if e.artifacts else None),
            "conversation_id": e.conversation_id,
            "partial_answer": e.answer,
            "hint": "任务还在跑。用 doubao_wait(conversation_id=...) 接着等，"
                    "或把 timeout 调大重发（重发会在同一会话里再问一遍，慎用）",
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_wait(conversation_id: str = "", timeout: int = 600) -> dict:
    prog = _current_progress()

    def on_progress(state):
        if prog:
            msg = (state or {}).get("timer") or (state or {}).get("phase") or ""
            if not msg:
                msg = "已等 %d 秒，豆包仍在处理" % int(time.time() - prog.started)
            prog.update(message=msg)
    try:
        with DoubaoCDP() as db:
            res = db.wait_for_answer(
                conversation_id=(conversation_id or None), timeout=timeout,
                on_progress=on_progress)
        return {"ok": True, **res}
    except CancelledError:
        raise
    except NeedsChoice as e:
        # wait 途中任务开始反问：别继续等到超时，把选项交回去让人选
        return {
            "ok": False,
            "status": "awaiting_choice",
            "error": str(e),
            "question": e.question,
            "choices": e.choices,
            "multi": e.multi,
            "step": e.step,
            "conversation_id": e.conversation_id or conversation_id,
            "hint": ("这是多选题，choice 用逗号分隔，如 \"1,3\"；"
                     "用 doubao_choose 选，任务会接着跑" if e.multi else
                     "用 doubao_choose(choice=序号或标题) 选一个，任务会接着跑"),
        }
    except BlockedDialog as e:
        return {
            "ok": False,
            "status": "blocked",
            "error": str(e),
            "dialog": e.dialog,
            "conversation_id": e.conversation_id or conversation_id,
            "hint": "豆包界面上弹了对话框，没人点掉任务就没法继续。"
                    "去客户端窗口把它处理掉，再 doubao_wait 接着等",
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_choose(choice: str = "", timeout: int = 300,
                       choices=None) -> dict:
    prog = _current_progress()

    def on_progress(state):
        if prog:
            msg = (state or {}).get("timer") or (state or {}).get("phase") or ""
            if not msg:
                msg = "已等 %d 秒，豆包仍在处理" % int(time.time() - prog.started)
            prog.update(message=msg)
    try:
        with DoubaoCDP() as db:
            if choices:
                # 整套问卷一次答完：每项对应一次面板，多选写 "1,3"
                res = db.answer_choices(choices, timeout=timeout,
                                        on_progress=on_progress)
                picked = "｜".join(f'{p["picked"]}({p["mode"]})'
                                   for p in res["picked"])
                answer, arts = res["answer"], res["artifacts"]
            else:
                p = db.pick_choice(choice)
                r = db._wait_reply(timeout=timeout, on_progress=on_progress)
                picked = f'{p["picked"]}({p["mode"]})'
                answer, arts = r["answer"], r["artifacts"]
            conv = db.current_conversation()
        dirs = {os.path.dirname(a["path"]) for a in arts}
        return {
            "ok": True,
            "status": "done",
            "choice": picked,
            "answer": answer,
            "artifacts": arts,
            "artifact_dir": dirs.pop() if len(dirs) == 1 else None,
            "conversation_id": conv.get("conversation_id"),
            "conversation_title": conv.get("title"),
        }
    except CancelledError:
        raise
    except NeedsChoice as e:
        return {
            "ok": False,
            "status": "awaiting_choice",
            "error": str(e),
            "question": e.question,
            "choices": e.choices,
            "hint": "又弹了新的选项，再调一次 doubao_choose",
        }
    except BlockedDialog as e:
        return {
            "ok": False,
            "status": "blocked",
            "error": str(e),
            "dialog": e.dialog,
            "conversation_id": e.conversation_id,
            "hint": "豆包界面上弹了对话框，没人点掉任务就没法继续。"
                    "去客户端窗口把它处理掉，再 doubao_wait(conversation_id=...) 接着等",
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_conversations(limit: int = 20, keyword: str = "") -> dict:
    try:
        with DoubaoCDP() as db:
            items = db.list_conversations(limit=limit, keyword=keyword)
            cur = db.current_conversation()
        return {
            "ok": True,
            "current_conversation_id": cur.get("conversation_id"),
            "count": len(items),
            "conversations": items,
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_conversation() -> dict:
    try:
        with DoubaoCDP() as db:
            conv = db.current_conversation()
        return {"ok": bool(conv.get("conversation_id")), **conv}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_messages(conversation_id: str = "", limit: int = 30,
                         max_chars: int = 4000) -> dict:
    try:
        with DoubaoCDP() as db:
            r = db.history(conversation_id=(conversation_id or None),
                           limit=limit, max_chars=max_chars)
        return {"ok": True, **r}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_library(kind: str = "workbench", limit: int = 30,
                        keyword: str = "", restore: bool = True) -> dict:
    try:
        with DoubaoCDP() as db:
            r = db.library(kind=kind, limit=limit, keyword=keyword,
                           restore=restore)
        return {"ok": True, **r}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_ask_file(question: str, path: str, timeout: int = 600,
                         conversation_id: str = "", cancel=None) -> dict:
    if not os.path.exists(path):
        return {"ok": False, "error": f"路径不存在: {path}"}
    prompt = f"请读取这个本地路径：{path}\n\n{question}"
    try:
        with DoubaoCDP() as db:
            ans = db.ask(prompt, timeout=timeout,
                         conversation_id=(conversation_id or None),
                         cancel_check=cancel)
        return {"ok": True, "answer": ans, "path": path}
    except CancelledError:
        raise
    except NeedsChoice as e:
        return {
            "ok": False,
            "status": "awaiting_choice",
            "error": str(e),
            "question": e.question,
            "choices": e.choices,
            "multi": e.multi,
            "step": e.step,
            "conversation_id": e.conversation_id,
            "hint": ("这是多选题，choice 用逗号分隔，如 \"1,3\"；"
                     "用 doubao_choose 选，任务会接着跑" if e.multi else
                     "用 doubao_choose(choice=序号或标题) 选一个，任务会接着跑"),
        }
    except BlockedDialog as e:
        return {
            "ok": False,
            "status": "blocked",
            "error": str(e),
            "dialog": e.dialog,
            "conversation_id": e.conversation_id,
            "hint": "豆包界面上弹了对话框，没人点掉任务就没法继续。"
                    "去客户端窗口把它处理掉，再 doubao_wait(conversation_id=...) 接着等",
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_cloud_get(conversation_id: str = "", path: str = "",
                          dest: str = "", timeout: int = 240,
                          max_bytes: int = None, cancel=None) -> dict:
    """取回云电脑会话里的产物文件；path 为空（或以 / 结尾）时列出云端目录。

    做法：同一个云电脑会话里继续追问，云端终端把文件 base64 贴回正文，
    本地解码 → 校验 sha256 → 落盘。小文件一条追问（20~60 秒）；大文件按
    120 行一段逐段要（每段约 6.8KB 原文），越大越慢。
    """
    prog = _current_progress()

    def tick(msg):
        if prog:
            try:
                prog.update(message=msg)
            except Exception:
                pass

    limit = MAX_BYTES if not max_bytes else int(max_bytes)
    try:
        with DoubaoCDP() as db:
            db.connect()
            cid = (conversation_id or "").strip()
            if cid:
                db.open_conversation(cid)
            else:
                cid = (db.current_conversation() or {}).get("conversation_id") or ""
            if not cid:
                raise CloudFetchError(
                    "没拿到会话 ID：请传 conversation_id，或先切到要取文件的云电脑会话",
                    reason="no_conversation")
            env_text = db.current_env() or ""
            if "云电脑" not in env_text:
                return {
                    "ok": False, "status": "not_cloud", "conversation_id": cid,
                    "error": "当前会话不是云电脑环境（界面显示：%s）"
                             % (env_text or "本地电脑"),
                    "hint": "doubao_cloud_get 只对云电脑会话有效；"
                            "本地会话的产物看 doubao_ask 返回的 artifacts",
                }
            st = db.task_state()
            if st.get("working") and st.get("break_visible"):
                return {
                    "ok": False, "status": "running", "conversation_id": cid,
                    "progress": st,
                    "hint": "会话里还有任务在跑，先用 doubao_wait(conversation_id=...) "
                            "等它跑完再取",
                }
            workdir = cloud_workdir(cid)

            # ── 列目录 ──
            raw_path = str(path or "").strip()
            if not raw_path or raw_path.endswith("/"):
                target_dir = resolve_cloud_path(raw_path, workdir) or workdir
                if len(target_dir) > 1:
                    target_dir = target_dir.rstrip("/")
                tick("列云电脑目录：%s" % target_dir)
                res = db.ask_until(list_prompt(target_dir), check=lambda t: False,
                                   timeout=timeout, cancel_check=cancel)
                ans = res.get("text") or ""
                files = parse_list_output(ans)
                if not files and looks_not_found(ans):
                    return {
                        "ok": False, "status": "not_found", "conversation_id": cid,
                        "cloud_dir": target_dir,
                        "error": "云端目录不存在或读不到：%s" % target_dir,
                        "detail": ans[:300],
                    }
                return {
                    "ok": True, "status": "done", "mode": "list",
                    "conversation_id": cid,
                    "cloud_dir": target_dir, "cloud_workdir": workdir,
                    "count": len(files), "files": files,
                    "note": None if files else "云端目录下没找到文件（目录为空，或沙箱已被回收）",
                    "hint": "用 doubao_cloud_get(conversation_id=..., path=云端路径) 取某个文件",
                }

            # ── 取文件 ──
            target = resolve_cloud_path(raw_path, workdir)
            tick("问云端文件信息：%s" % target)

            def _meta_ready(t):
                m = parse_meta(t)
                if m["size"] is not None and m["sha256"]:
                    return True
                if looks_not_found(t):
                    raise CloudFetchError(
                        "云端读不到这个文件：%s" % target, reason="not_found",
                        detail={"answer": (t or "")[:300]},
                        hint="先用 doubao_cloud_get(conversation_id=..., path='') 列目录看看路径；"
                             "沙箱被回收后旧文件也会没了")
                return False

            meta_res = db.ask_until(meta_prompt(target), check=_meta_ready,
                                    timeout=timeout, cancel_check=cancel)
            meta_text = meta_res.get("text") or ""
            meta = parse_meta(meta_text)
            size, want_sha = meta["size"], meta["sha256"]
            if size is None or not want_sha:
                raise CloudFetchError(
                    "云端没返回文件大小/sha256（可能路径是目录，或模型没照做）",
                    reason="meta_failed", detail={"answer": meta_text[:300]})
            if size > limit:
                raise CloudFetchError(
                    "文件 %d 字节，超过单次取回上限 %d 字节" % (size, limit),
                    reason="too_big", detail={"size": size, "max_bytes": limit},
                    hint="可以调大 max_bytes，或先在云端把文件压缩/拆小再取")

            local_path = local_save_path(cid, target, dest)
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            if size == 0:
                with open(local_path, "wb") as f:
                    f.write(b"")
                return {
                    "ok": True, "status": "done", "mode": "get",
                    "conversation_id": cid, "cloud_path": target,
                    "local_path": local_path, "size": 0,
                    "sha256": hashlib.sha256(b"").hexdigest(),
                    "verified": True, "chunks": 0,
                }

            chunks = plan_chunks(size)
            parts = []
            for idx, (first, last) in enumerate(chunks, 1):
                want = expected_chars(size, first, last)
                tick("取第 %d/%d 段（共 %d 字节）" % (idx, len(chunks), size))
                got = ""
                last_text = ""
                for attempt in range(2):
                    res = db.ask_until(
                        chunk_prompt(target, first, last),
                        check=lambda t, want=want: len(extract_b64_answer(t, want)) >= want,
                        timeout=timeout, cancel_check=cancel)
                    last_text = res.get("text") or ""
                    got = extract_b64_answer(last_text, want)
                    if len(got) == want:
                        break
                if len(got) != want:
                    raise CloudFetchError(
                        "第 %d/%d 段没取全（要 %d 字符，拿到 %d 字符）"
                        % (idx, len(chunks), want, len(got)),
                        reason="chunk_failed",
                        detail={"chunk": idx, "chunks": len(chunks),
                                "want_chars": want, "got_chars": len(got),
                                "answer": last_text[:200]})
                parts.append(got)

            raw = decode_b64("".join(parts))
            if len(raw) != size:
                raise CloudFetchError(
                    "解出来的字节数不对：云端 %d 字节，拿到 %d 字节" % (size, len(raw)),
                    reason="size_mismatch")
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != want_sha:
                raise CloudFetchError(
                    "sha256 校验不过（内容可能抄错或被截断）",
                    reason="sha_mismatch",
                    detail={"cloud_sha256": want_sha, "local_sha256": actual_sha})
            with open(local_path, "wb") as f:
                f.write(raw)
            return {
                "ok": True, "status": "done", "mode": "get",
                "conversation_id": cid, "cloud_path": target,
                "local_path": local_path, "size": size,
                "sha256": actual_sha, "verified": True,
                "chunks": len(chunks),
            }
    except CloudFetchError as e:
        out = {"ok": False, "status": e.reason, "error": str(e)}
        if e.detail:
            out["detail"] = e.detail
        if e.hint:
            out["hint"] = e.hint
        return out
    except CancelledError:
        raise
    except NeedsChoice as e:
        return {
            "ok": False, "status": "awaiting_choice", "error": str(e),
            "question": e.question, "choices": e.choices,
            "multi": e.multi, "step": e.step,
            "conversation_id": e.conversation_id,
            "hint": "云端反问澄清了：用 doubao_choose 选一个，选完再重新调用 doubao_cloud_get",
        }
    except BlockedDialog as e:
        return {
            "ok": False, "status": "blocked", "error": str(e),
            "dialog": e.dialog, "conversation_id": e.conversation_id,
            "hint": "豆包界面上弹了对话框，没人点掉就没法继续。"
                    "去客户端窗口把它处理掉，再重新调用 doubao_cloud_get",
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_models() -> dict:
    try:
        with DoubaoCDP() as db:
            items = db.list_models()
            cur = db.current_model()
        return {"ok": bool(items), "current": cur, "count": len(items), "models": items}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint(), **_shot_note()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint(), **_shot_note()}


def tool_doubao_status() -> dict:
    st = DoubaoCDP().status()
    st["client_exe_exists"] = os.path.exists(CLIENT_EXE)
    health = st.get("health") or {}
    missing = health.get("missing_required") or []
    warnings = []
    if st.get("cdp_alive") and not st.get("error") and health and not health.get("error"):
        if missing:
            warnings.append("关键界面节点缺失：%s。客户端可能刚改版，或页面还没加载好"
                            % "、".join(missing))
        if health.get("dialog"):
            warnings.append("界面上有弹窗挡着：%s"
                            % ((health["dialog"].get("text") or "")[:60]))
        if health.get("options_panel"):
            warnings.append("界面上有待选的选项面板，可用 doubao_choose 回答")
    st["selectors_ok"] = (not missing) if health and not health.get("error") else None
    st["warnings"] = warnings
    # 关键节点缺失（改版或没加载完）时不算可用，别让调用方白跑一趟
    st["usable"] = bool(st.get("cdp_alive") and st.get("has_input")
                        and st.get("logged_in") and not missing)
    st["server_version"] = SERVER_VERSION
    return st


def tool_doubao_launch(port: int = DEFAULT_CDP_PORT) -> dict:
    if DoubaoCDP(port=port).is_alive():
        return {"ok": True, "msg": "CDP 已在运行", "port": port}
    try:
        subprocess.Popen(
            [CLIENT_EXE, f"--remote-debugging-port={port}"],
            creationflags=0x00000008,
        )
        # 等它起来
        for _ in range(30):
            time.sleep(1)
            if DoubaoCDP(port=port).is_alive():
                time.sleep(8)
                return {"ok": True, "msg": "已启动", "port": port}
        return {"ok": False, "error": "启动后 CDP 仍未就绪，可能客户端已在运行但没开调试端口"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _hint() -> str:
    return (
        "请确认：1) 豆包客户端在运行且开了 --remote-debugging-port=9222；"
        "2) 已登录；3) 主界面已加载（不是登录页）。"
        "可用 doubao_status 检查，或 doubao_launch 启动。"
    )


# 会独占豆包窗口的工具。窗口只有一个，所以这些必须串行；
# 串行靠锁，不靠单线程读循环——否则一个三分钟的 ask 会把整个服务堵死。
CDP_TOOLS = {
    "doubao_ask", "doubao_ask_file",
    "doubao_cloud_get",
    "doubao_conversations", "doubao_conversation", "doubao_models",
    "doubao_messages",
    "doubao_library",
    "doubao_status", "doubao_launch",
}

DISPATCH = {
    "doubao_ask": lambda a, c=None: tool_doubao_ask(
        a.get("question", ""), int(a.get("timeout", 300)),
        a.get("conversation_id", ""), c, a.get("mode", "work"),
        a.get("model", ""), a.get("files") or [],
        a.get("env", ""), a.get("permission", ""), a.get("project", ""),
        bool(a.get("restore", False))),
    "doubao_ask_file": lambda a, c=None: tool_doubao_ask_file(
        a.get("question", ""), a.get("path", ""), int(a.get("timeout", 600)),
        a.get("conversation_id", ""), c),
    "doubao_cloud_get": lambda a, c=None: tool_doubao_cloud_get(
        a.get("conversation_id", ""), a.get("path", ""), a.get("dest", ""),
        int(a.get("timeout", 240)),
        int(a["max_bytes"]) if a.get("max_bytes") is not None else None, c),
    "doubao_conversations": lambda a, c=None: tool_doubao_conversations(
        int(a.get("limit", 20)), a.get("keyword", "")),
    "doubao_conversation": lambda a, c=None: tool_doubao_conversation(),
    "doubao_messages": lambda a, c=None: tool_doubao_messages(
        a.get("conversation_id", ""), int(a.get("limit", 30)),
        int(a.get("max_chars", 4000))),
    "doubao_library": lambda a, c=None: tool_doubao_library(
        a.get("kind", "workbench"), int(a.get("limit", 30)),
        a.get("keyword", ""), bool(a.get("restore", True))),
    "doubao_models": lambda a, c=None: tool_doubao_models(),
    "doubao_choose": lambda a, c=None: tool_doubao_choose(
        a.get("choice", ""), int(a.get("timeout", 300)),
        a.get("choices") or []),
    "doubao_wait": lambda a, c=None: tool_doubao_wait(
        a.get("conversation_id", ""), int(a.get("timeout", 600))),
    "doubao_status": lambda a, c=None: tool_doubao_status(),
    "doubao_launch": lambda a, c=None: tool_doubao_launch(int(a.get("port", DEFAULT_CDP_PORT))),
}


# ─────────────────────────── MCP stdio 协议 ───────────────────────────

# 多个工作线程会同时写 stdout，必须加锁，否则两行 JSON 会交错成废数据
_WRITE_LOCK = threading.Lock()

# 进度通知的默认节流间隔（秒）。客户端没给 progressToken 时完全不发。
PROGRESS_MIN_INTERVAL = 2.0

# 豆包窗口级互斥：同一时刻只允许一个工具真的去操作界面
_CDP_LOCK = threading.Lock()
# 已取消的请求 id 集合
_CANCEL_LOCK = threading.Lock()
_CANCELLED = set()


def _send(obj: dict):
    data = json.dumps(obj, ensure_ascii=False)
    with _WRITE_LOCK:
        sys.stdout.write(data + "\n")
        sys.stdout.flush()


def _reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    _send(msg)


def _mark_cancelled(mid):
    with _CANCEL_LOCK:
        _CANCELLED.add(mid)


def _is_cancelled(mid) -> bool:
    with _CANCEL_LOCK:
        return mid in _CANCELLED


def _clear_cancelled(mid):
    with _CANCEL_LOCK:
        _CANCELLED.discard(mid)


def _log(text: str):
    """日志走 stderr，不污染 stdout 的 JSON-RPC 流"""
    with _WRITE_LOCK:
        sys.stderr.write(f"[doubao-mcp] {text}\n")
        sys.stderr.flush()


class Progress:
    """按 _meta.progressToken 往客户端推 notifications/progress。

    MCP 里 progress 是「可选、尽力而为」：客户端没给 token 就一条都不发；
    给了就按客户端的节奏推。这里再加一层节流（默认 2 秒一条），
    否则 ask 每轮轮询都发一条，stdio 会被刷满。
    """

    def __init__(self, token, total: int = None, min_interval: float = None):
        self.token = token
        self.total = total
        self.min_interval = (PROGRESS_MIN_INTERVAL if min_interval is None
                             else min_interval)
        self._last = 0.0
        self.started = time.time()

    def update(self, seconds=None, message: str = "") -> bool:
        """发一条进度；返回是否真的发了（没 token / 被节流都返回 False）"""
        if self.token is None:
            return False
        now = time.time()
        if now - self._last < self.min_interval:
            return False
        self._last = now
        secs = int(seconds if seconds is not None else now - self.started)
        params = {"progressToken": self.token, "progress": secs}
        if self.total:
            params["total"] = self.total
        if message:
            params["message"] = message
        _send({"jsonrpc": "2.0", "method": "notifications/progress",
               "params": params})
        return True


# 每个工作线程各自持一份进度上报器，工具函数通过 _current_progress() 拿
_PROGRESS_LOCAL = threading.local()


def _current_progress():
    return getattr(_PROGRESS_LOCAL, "reporter", None)


def _set_progress(reporter):
    _PROGRESS_LOCAL.reporter = reporter


def _handle_tool_call(mid, params):
    """在工作线程里跑。协议层不阻塞，界面层由 _CDP_LOCK 串行。"""
    name = params.get("name")
    args = params.get("arguments") or {}
    fn = DISPATCH.get(name)
    if not fn:
        _reply(mid, {"content": [{"type": "text", "text": f"未知工具: {name}"}],
                     "isError": True})
        return
    _log(f"call {name} #{mid} {json.dumps(args, ensure_ascii=False)[:200]}")
    cancel = lambda: _is_cancelled(mid)

    # 客户端在 params._meta 里塞了 progressToken，就按节流实时报进度
    meta = params.get("_meta") or {}
    timeout = args.get("timeout")
    reporter = Progress(meta.get("progressToken"),
                        total=int(timeout) if isinstance(timeout, (int, float)) else None)
    _set_progress(reporter)
    try:
        if cancel():
            _reply(mid, error={"code": -32800, "message": "请求已取消"})
            return
        if name in CDP_TOOLS:
            # 排队期间也要能被取消：不能死等锁
            while not _CDP_LOCK.acquire(timeout=0.5):
                if cancel():
                    _reply(mid, error={"code": -32800, "message": "请求已取消（排队中）"})
                    return
            try:
                out = fn(args, cancel)
            finally:
                _CDP_LOCK.release()
        else:
            out = fn(args, cancel)

        if out is None:
            out = {"ok": False, "error": "工具没有返回结果"}
        text = json.dumps(out, ensure_ascii=False, indent=1)
        _reply(mid, {
            "content": [{"type": "text", "text": text}],
            "isError": not out.get("ok", True),
        })
    except CancelledError as e:
        # 取消不是“工具失败”，用 JSON-RPC 的 -32800 单独表示
        _reply(mid, error={"code": -32800, "message": str(e)})
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        _reply(mid, {"content": [{"type": "text",
                                  "text": json.dumps(out, ensure_ascii=False)}],
                     "isError": True})
    finally:
        _clear_cancelled(mid)
        _set_progress(None)


def serve():
    _log(f"MCP server starting (stdio), server {SERVER_VERSION}, "
         f"protocol <= {LATEST_PROTOCOL}")
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="rpc")
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as e:
                _log(f"parse error: {e}")
                continue

            method = req.get("method")
            mid = req.get("id")
            params = req.get("params") or {}

            # 通知类：没有 id，按规范不需要回。唯独取消必须立刻记下来，
            # 否则客户端点了停止，工作线程还在那儿慢跑。
            if mid is None:
                if method == "notifications/cancelled":
                    rid = params.get("requestId")
                    if rid is not None:
                        _mark_cancelled(rid)
                        _log(f"cancel #{rid}")
                continue

            if method == "initialize":
                _reply(mid, {
                    "protocolVersion": negotiate_protocol(
                        params.get("protocolVersion")),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "doubao-client", "version": SERVER_VERSION},
                })
            elif method == "tools/list":
                _reply(mid, {"tools": TOOLS})
            elif method == "tools/call":
                # 丢给线程池：读循环立刻回去读下一行，长任务不再堵住协议层
                pool.submit(_handle_tool_call, mid, params)
            elif method == "ping":
                # 2026-07-28 版规范已删除 ping（保活交给传输层）。
                # 留着只为兼容旧客户端，不再算作能力声明。
                _reply(mid, {})
            else:
                _reply(mid, error={"code": -32601, "message": f"未知方法: {method}"})
    finally:
        pool.shutdown(wait=True)


def cli():
    """命令行直接调用，便于调试"""
    if "--list-tools" in sys.argv:
        print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
        return
    if "--call" in sys.argv:
        i = sys.argv.index("--call")
        name = sys.argv[i + 1]
        args = {}
        if "--args" in sys.argv:
            j = sys.argv.index("--args")
            args = json.loads(sys.argv[j + 1])
        fn = DISPATCH.get(name)
        if not fn:
            print(f"未知工具: {name}")
            sys.exit(1)
        out = fn(args, None)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    serve()


if __name__ == "__main__":
    cli()
