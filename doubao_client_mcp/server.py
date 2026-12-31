# -*- coding: utf-8 -*-
"""
豆包 MCP Server

把豆包客户端的对话能力封装成 MCP 工具，供任意支持 MCP 的智能体调用。

设计要点：
  - 只走客户端 CDP，不构造 HTTP 请求（网页接口被平台风控拒绝）
  - 保留本地文件读取能力（这是客户端独有优势）
  - 无第三方 MCP 依赖，手写 JSON-RPC over stdio，零安装成本

用法：
  python server.py              # 启动 MCP stdio 服务
  python server.py --list-tools # 列出工具 schema
  python server.py --call doubao_ask --args '{"question":"你好"}'
"""
import sys
import os
import json
import re
import time
import hashlib
import threading
import argparse

from contextlib import contextmanager

from .validation import validate
from . import background_status, diagnostics, smart
from concurrent.futures import ThreadPoolExecutor

# stdio 必须固定 UTF-8：Windows 上按区域设置可能退化成 GBK，
# 豆包的回复里带 emoji 或生僻符号时会直接 UnicodeEncodeError。
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from .cdp_client import (DoubaoCDP, CDPError, CancelledError, StillRunning,
                         NeedsChoice, SendUnknown, BlockedDialog, DEFAULT_CDP_PORT, CLIENT_EXE,
                         cloud_workdir)
from . import __version__ as SERVER_VERSION
from .cloud_fetch import CloudFetchError
from .cloud_transfer import transfer
from . import jobs, turn, instances, rich, cloud_cache, usage, history_search, capabilities
from .runtime import load_turn, save_turn, window_lock, port_number
from . import deliveries, idle, managed, queue_store, queueing, routing, win_listener, workflows

# Only legacy versions use initialize. Modern requests negotiate per request.
SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]


def negotiate_protocol(want: str) -> str:
    """握手版本协商：客户端报的版本我们支持就回它，否则回我们的最高版本。

    规范要求服务端回自己支持的版本，由客户端决定继续还是断开；
    把客户端的版本原样抄回去等于虚报能力。
    """
    want = want.strip() if isinstance(want, str) else ""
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
                        "给了会先切换到该会话再提问；不传则新建会话。"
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
                        "恢复只在任务结束时尝试，期间仍会切页。避免打扰请用独立桌面。"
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
            "支持目录和文件，默认新建本地工作任务，也可指定已有会话。"
            "读目录/分析图片实测 3–5 分钟，接入方仍需放宽单次请求超时；"
            "独占窗口期间，其他界面请求排队，可用取消通知中止等待。"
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
            "使用当前 MCP 的桌面配置。DOUBAO_DESKTOP=background 时只启动独立桌面。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port": {
                    "type": "integer",
                    "description": "默认使用 MCP 配置，独立桌面默认 9444，交互式主实例默认 9222"
                }
            }
        }
    },
]

_SCHEMAS = {t["name"]: t["inputSchema"]["properties"] for t in TOOLS}
_CID = {"type": "string", "description": "指定目标会话 ID"}
_SCHEMAS["doubao_ask_file"]["conversation_id"] = _CID
_SCHEMAS["doubao_choose"].update(conversation_id=_CID, panel_id={
    "type": "string", "description": "上一轮返回的题目标识，防止误选另一道题"})

def _register(name, description, properties, required=()):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    TOOLS.append({"name": name, "description": description, "inputSchema": schema})
    _SCHEMAS[name] = properties


_TID = {"type": "string", "description": "后台任务 ID，可在重启后使用"}
_REQUEST = {"type": "string", "description": "调用方请求号。相同请求号只派发一次"}
_BACKGROUND = {"type": "boolean", "default": False,
               "description": "确认发送后立即返回任务 ID。此选项不隔离窗口，需要另配 DOUBAO_DESKTOP=background。"}
for _name in ("doubao_ask", "doubao_ask_file"):
    _SCHEMAS[_name].update(background=_BACKGROUND, request_id=_REQUEST)
for _name in ("doubao_wait", "doubao_choose"):
    _SCHEMAS[_name]["task_id"] = _TID
_SCHEMAS["doubao_launch"]["isolated"] = {"type": "boolean",
    "description": "默认遵循 MCP 配置。独立用户目录需单独登录，后台桌面始终使用独立目录。"}
_SCHEMAS["doubao_launch"]["wait_ready"] = {"type": "integer", "minimum": 0, "maximum": 600,
    "description": f"仅限独立后台。端口接通后等待界面就绪的秒数。托管模式冷启动默认 {managed.COLD_READY_SECONDS} 秒，其他情况默认 0。"}
_register("doubao_tasks", "列出本机已登记的后台任务，不切换窗口，不读取对话正文。",
          {"limit": {"type": "integer", "default": 30}, "status": {"type": "string"}})
_register("doubao_task", "读取已保存的任务。refresh 回到原会话收取进度或结果，cancel 尝试停止本轮，"
          "recover 仅核对送达不明的原消息，需明确提供 conversation_id。"
          "forget 仅清除本机任务记录和请求号，不停止或删除豆包会话。",
          {"task_id": _TID, "action": {"type": "string", "default": "get",
           "enum": ["get", "refresh", "recover", "cancel", "forget"]}, "conversation_id": _CID,
           "timeout": {"type": "integer", "default": 8}}, ["task_id"])
_register("doubao_batch", "串行操作同一窗口，分别派发多个后台任务。按原顺序返回任务号，"
          "可用任务号分别续等。需要为每个任务提供 question。",
          {"tasks": {"type": "array", "minItems": 1, "items": {"type": "object",
                     "properties": _SCHEMAS["doubao_ask"], "required": ["question"]}},
           "request_id": _REQUEST}, ["tasks"])


_SCHEMAS["doubao_cloud_get"].update(
    paths={"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8,
           "description": "按顺序取回的文件路径，与 path 二选一"},
    cache={"type": "boolean", "default": True, "description": "缓存分段以便中断后续传。设为 false 可禁用。"})
_register("doubao_cloud_cache_clear", "清除本机已缓存的云文件分块，不删已下载的文件。",
          {"conversation_id": _CID, "older_than_days": {"type": "number", "default": 0, "minimum": 0}})
_REPLY = {"task_id": _TID, "conversation_id": _CID,
          "answer_id": {"type": "string", "description": "助手消息 ID，来自 ask、wait 或 messages"}}
_register("doubao_sources", "分别读取指定回复的引用卡片、检索参考资料和正文链接。"
          "传 task_id，或同时传 conversation_id 与 answer_id。", dict(
          _REPLY, expand={"type": "boolean", "default": True,
                          "description": "临时展开该条回复中的搜索资料列表，读完尝试恢复"}))
_register("doubao_media", "将该条助手消息中可取回的图片或视频保存到本机，重名保留旧文件。"
          "传 task_id，或同时传 conversation_id 与 answer_id。", dict(
          _REPLY, dest={"type": "string", "description": "保存目录，默认 ~/Doubao/media/会话ID"},
          kind={"type": "string", "enum": ["image", "video"], "description": "只取指定类型，保留原序号"},
          index={"type": "integer", "minimum": 0, "default": 0, "description": "序号从 1 开始，0 表示全部"},
          max_bytes={"type": "integer", "minimum": 1, "default": rich.DEFAULT_MEDIA_BYTES}))


_ABILITY = {
    "workbench": {"type": "string", "description": "新建 work 任务时指定完整工作台名"},
    "skill": {"type": "string", "description": "输入区中的可用技能全名。不自动安装或授权"},
    "reasoning": {"type": "string", "description": "推理强度，先查 doubao_capabilities",
                  "enum": ["低", "中", "高", "极高", "最高", "low", "medium", "high", "xhigh", "max"]},
    "web_search": {"type": "boolean", "description": "要求设置联网开关。没有可核验的开关时不发送"}
}
_SCHEMAS["doubao_ask"].update(_ABILITY)
_register("doubao_capabilities", "检查当前输入区可用的技能、工作台、推理强度和联网开关。"
          "工作台列表需在空白工作页检查，期间会切页后返回。", {})
_register("doubao_search", "在指定会话或侧栏可见的最近几个会话中检索文字。"
          "会临时切换窗口，返回匹配片段和消息 ID，不建立本地索引。", {
    "query": {"type": "string", "minLength": 1},
    "conversation_ids": {"type": "array", "items": _CID, "minItems": 1},
    "limit": {"type": "integer", "minimum": 1, "default": 20},
    "max_conversations": {"type": "integer", "minimum": 1, "default": 5}
}, ["query"])
_register("doubao_export", "按消息 ID 增量导出指定会话正文。仅完整扫描成功才写 JSON 或 Markdown 文件。", {
    "conversation_id": _CID, "destination": {"type": "string", "description": "目标 .md 或 .json 的本机绝对路径"},
    "after_message_id": {"type": "string", "description": "从这条消息之后开始，不含该条"}
}, ["conversation_id", "destination"])
_register("doubao_usage", "查看本机按自然日汇总的调用次数、状态和耗时，不估算费用。"
          "clear=true 清除全部用量统计。", {
    "days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 3660},
    "clear": {"type": "boolean", "default": False}
})
_compare_props = {k: _SCHEMAS["doubao_ask"][k] for k in
                  ("question", "env", "mode", "reasoning", "web_search", "files", "request_id")}
_register("doubao_compare", "把同一问题按模型分别派到新会话，返回有序任务号。"
          "每个模型各发送一次，可能消耗多份额度。可用 doubao_collect 一并收取。", dict(
    _compare_props, models={"type": "array", "items": {"type": "string", "minLength": 1},
                            "minItems": 2, "uniqueItems": True}), ["question", "models"])
_register("doubao_collect", "按提交顺序收取一批任务。已完成的直接用本机结果。"
          "未完成的逐一回到目标会话检查，每项最多等待 timeout 秒。", {
    "task_ids": {"type": "array", "items": _TID, "minItems": 1},
    "timeout": {"type": "integer", "minimum": 0, "default": 8},
    "refresh": {"type": "boolean", "default": True}
}, ["task_ids"])


_register("doubao_doctor", "生成可分享的环境自检，省略会话、路径、账号及页面文字。"
          "可写入指定的本地 JSON 文件，拒绝覆盖。", {
    "destination": {"type": "string", "description": "可选，已有目录下的绝对 .json 路径"}
})
_register("doubao_background_status", "只读检查 Windows 专用后台的登录、计时、受阻原因和本地任务。"
          "不会唤醒、续时、退出或收取任务。剩余秒数表示距空闲检查的时间。", {
    "probe": {"type": "boolean", "default": True,
              "description": "检查已验证的页面，或在没有监听时核对专用配置的残留进程。关闭后略过这两步"},
    "limit": {"type": "integer", "minimum": 0, "maximum": 100, "default": 10,
              "description": "任务和队列分别显示的明细上限，0 仅看计数"}
})
_SCHEMAS["doubao_launch"]["port"].update(minimum=1, maximum=65535)
_SCHEMAS["doubao_ask"]["question"]["minLength"] = 1
_SCHEMAS["doubao_ask_file"]["question"]["minLength"] = 1
_SCHEMAS["doubao_ask_file"]["path"]["minLength"] = 1
_SCHEMAS["doubao_ask"]["files"]["items"]["minLength"] = 1
_SCHEMAS["doubao_cloud_get"]["max_bytes"]["minimum"] = 1
_ROUTE = {
    "strategy": {"type": "string", "enum": list(routing.STRATEGIES),
                 "description": "按实时菜单标签选模。auto 在本地分析问题，未指定时沿用原模型。"},
    "preferred": {"type": "array", "items": {"type": "string", "minLength": 1},
                  "minItems": 1, "uniqueItems": True, "description": "有序模型全名名单，全部不匹配就停止"}
}
_SCHEMAS["doubao_ask"].update(_ROUTE)
_register("doubao_route", "根据当前模型菜单给出本地选模建议。不会发送问题、切换模型或启用联网。",
          dict(_ROUTE, question={"type": "string"}))
_QUEUE_ITEM = {"type": "object", "additionalProperties": False, "required": ["question"],
               "properties": {k: v for k, v in _SCHEMAS["doubao_ask"].items()
                              if k not in ("request_id", "background", "timeout")}}
_BUDGET = {"type": "integer", "minimum": 1, "default": 300,
           "description": "本次调度预算秒数。正在执行的单次客户端操作可能稍后完成"}
_register("doubao_queue", "按 request_id 登记、逐项派发和收取。run 续跑，stage 只登记，get/list 只查本机，"
          "forget 仅忘记队列映射，保留子任务。默认不保存问题，未发完时请附原 tasks 续跑。",
          {"action": {"type": "string", "enum": ["run", "stage", "get", "list", "forget"], "default": "run"},
           "request_id": _REQUEST, "tasks": {"type": "array", "minItems": 1, "items": _QUEUE_ITEM},
           "limit": {"type": "integer", "minimum": 1, "default": 30}, "timeout": _BUDGET,
           "continue_on_error": {"type": "boolean", "default": False},
           "save_inputs": {"type": "boolean", "default": False,
                           "description": "用 Windows 当前用户 DPAPI 加密保存待执行参数，完成后清除"}})
_register("doubao_resume", "按任务号自动续收。只对已确认的任务恢复读取，专用后台未启动时按需拉起。"
          "不会重发原问题或替人选择。", {"task_id": _TID, "timeout": _BUDGET}, ["task_id"])
workflows.register(_register)
smart.register(_register)
INPUT_SCHEMAS = {item["name"]: item["inputSchema"] for item in TOOLS}
for _schema in INPUT_SCHEMAS.values():
    _schema["additionalProperties"] = False
    if "timeout" in _schema["properties"]:
        _schema["properties"]["timeout"].setdefault("minimum", 0)
_SCHEMAS["doubao_batch"]["tasks"]["items"]["additionalProperties"] = False


class _InputError(ValueError):
    """An intentional argument error safe to show to the caller."""


def _validate_args(name, args):
    try:
        validate(args, INPUT_SCHEMAS[name])
    except ValueError as exc:
        # validate reports schema field names and indices, never the input values.
        raise _InputError(str(exc)) from None
    tasks = args.get("tasks", []) if name in ("doubao_batch", "doubao_queue") else []
    for item in [args, *tasks]:
        if "model" in item and item["model"] and any(k in item for k in _ROUTE):
            raise _InputError("显式模型与选模策略不能同时指定")
        if re.fullmatch(r"q:[0-9a-f]{32}:[0-9]+", item.get("request_id", "")):
            raise _InputError("这是队列内部请求号，请用队列的原 request_id 续跑")


def _error_text(exc):
    """Keep actionable tool errors, never echo arbitrary library or OS messages."""
    if isinstance(exc, (_InputError, CDPError, CloudFetchError, queue_store.QueueError, deliveries.DeliveryError)):
        return str(exc)
    if isinstance(exc, OSError):
        return "系统操作失败，请检查文件、权限或客户端连接"
    if isinstance(exc, ValueError):
        # Older helpers use plain ValueError. Only pass through fixed instructions.
        if str(exc) in (
            "request_id 对应另一份任务参数，请使用新的请求号", "当前实例找不到这个任务号",
            "请提供有效的会话 ID", "请提供非空的会话 ID 列表，省略时才会查侧栏",
            "请提供 JSON 或 Markdown 文件的绝对路径", "已要求独立实例，禁止使用主端口 9222",
            "DOUBAO_DESKTOP 仅支持 interactive 或 background，未连接客户端",
            "DOUBAO_ISOLATED 应为 0 或 1，未连接客户端",
            "端口必须为十进制整数", "端口必须在 1 到 65535 之间",
        ):
            return str(exc)
        return "参数或配置无效，请检查工具参数、任务号及实例配置"
    return "工具执行异常，请先核对当前任务状态，避免重复操作"


def _doctor(args, cancel):
    try:
        status = tool_doubao_status()
    except Exception:
        status = {"error": True}
    return diagnostics.report(status, args.get("destination", ""))


def client():
    port = port_number()
    db = DoubaoCDP() if port == DEFAULT_CDP_PORT else DoubaoCDP(port=port)
    db.stop_on_cancel = False
    return db


def _shot_note() -> dict:
    """Screenshots are opt-in. A report may contain another private conversation."""
    if os.getenv("DOUBAO_MCP_SCREENSHOTS", "").lower() not in {"1", "true", "yes"}:
        return {}
    try:
        with client() as db:
            return {"screenshot": db.screenshot()}
    except Exception:
        return {}


def _progress(state):
    prog = _current_progress()
    if prog:
        msg = state.get("timer") or state.get("phase") or "正在等待豆包处理"
        prog.update(message=msg)


def _panel_id(panel):
    fields = [panel.get(k) for k in ("question", "step", "multi", "choices")]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf8")).hexdigest()[:24]


def _pending(exc, cid=""):
    cid = getattr(exc, "conversation_id", "") or cid
    if isinstance(exc, StillRunning):
        return dict(ok=True, status="running", progress=exc.progress,
                    artifacts=exc.artifacts, partial_answer=exc.answer,
                    conversation_id=cid, hint="用 doubao_wait 续等，无需重发")
    if isinstance(exc, NeedsChoice):
        panel = dict(question=exc.question, choices=exc.choices, step=exc.step, multi=exc.multi)
        return dict(ok=True, status="awaiting_choice", conversation_id=cid,
                    panel_id=_panel_id(panel), **panel,
                    hint="用 doubao_choose 回答，传入本次的会话 ID 和 panel_id")
    if isinstance(exc, BlockedDialog):
        return dict(ok=True, status="blocked", dialog=exc.dialog,
                    conversation_id=cid, hint="请在客户端处理对话框，然后续等")
    if isinstance(exc, SendUnknown):
        return dict(ok=False, status="send_unknown", conversation_id=cid,
                    error=str(exc), hint="请先核对本轮记录，避免重复发送")
    return dict(ok=False, status="error", error=_error_text(exc), conversation_id=cid, **_shot_note())


def _turn(operation, cid="", restore=False, resume=False, job=None, task_id=""):
    """Share one lifecycle for ask, wait and choose, including recovery metadata."""
    db = None
    try:
        if task_id:
            job = jobs.get(task_id)
            if cid and cid != job.cid:
                raise _InputError("任务与会话 ID 不匹配")
            if job.result["status"] in jobs.FINAL:
                return job.view()
            if job.result["status"] == "dispatching":
                return jobs.replay(job)
            if not job.cid or not job.context.get("confirmed"):
                return dict(job.view(), hint="尚未确认原任务，请核对记录后再决定下一步")
            cid = job.cid
            restore = restore or bool(job.context.get("restore"))
        with client() as db:
            previous = (db.current_conversation().get("conversation_id") if restore else "")
            if resume and not cid:
                cid = db.current_conversation().get("conversation_id") or ""
            if resume and not job:
                job = jobs.active(cid)
            ctx = job.context if job else load_turn(cid) if resume else {}
            if not resume:
                ctx["managed_send"] = True
                if restore:
                    ctx["restore"] = True
            elif not ctx:
                ctx["observed_only"] = True
            if job:
                ctx["task_id"] = job.id
            if cid:
                ctx["conversation_id"] = cid
            db.turn_context = ctx
            def persist():
                if job:
                    job.update(db.turn_context)
                else:
                    save_turn(db.turn_context)
            db.on_turn_update = persist
            try:
                try:
                    result = operation(db, cid)
                    conv = db.current_conversation()
                    target = db.turn_context.get("conversation_id") or cid
                    current = conv.get("conversation_id")
                    if target and target != current:
                        raise CDPError("窗口会话已经改变，请重新定位原会话")
                    result.setdefault("conversation_id", current)
                    result.setdefault("conversation_title", conv.get("title"))
                    result.setdefault("ok", True)
                    result.setdefault("status", "done")
                except CancelledError:
                    raise
                except (StillRunning, NeedsChoice, BlockedDialog, SendUnknown) as exc:
                    result = _pending(exc, db.turn_context.get("conversation_id") or cid)
                context = db.turn_context
                cid = result.get("conversation_id") or context.get("conversation_id") or cid
                result["conversation_id"] = cid
                if cid:
                    context["conversation_id"] = cid
                if result.get("panel_id"):
                    context["panel_id"] = result["panel_id"]
                if getattr(db, "artifact_candidates", None):
                    result["artifact_candidates"] = db.artifact_candidates
                arts = result.get("artifacts") or []
                dirs = {os.path.dirname(a["path"]) for a in arts}
                result["artifact_dir"] = dirs.pop() if len(dirs) == 1 else None
                if not job:
                    save_turn(context, done=result["status"] == "done")
                for field in ("question_id", "answer_id", "model", "capabilities", "env", "routing"):
                    if context.get(field):
                        result[field] = context[field]
                if result["status"] == "done" and result.get("answer_id"):
                    result.update(rich.collect_rich(db, cid, result["answer_id"],
                                                    expand=instances.background_desktop()))
                    result["retrieved_at"] = int(time.time())
                return job.update(context, result) if job else result
            finally:
                if previous:
                    try:
                        active = db.current_conversation().get("conversation_id")
                        expected = db.turn_context.get("conversation_id") or cid
                        if active == expected and active != previous:
                            db.open_conversation(previous)
                    except CDPError:
                        pass
    except Exception as exc:
        # Cancelling an RPC does not prove that the desktop stopped or even sent it.
        cancelled = isinstance(exc, CancelledError)
        stopped = cancelled and (getattr(db, "last_stop", None) or {}).get("stopped")
        if not resume or stopped:
            context = getattr(db, "turn_context", None) or (job.context if job else {})
            if stopped:
                status = "cancelled"
            elif context.get("confirmed"):
                status = "running"
            elif getattr(db, "_enter_attempted", False):
                status = "send_unknown"
            else:
                status = "cancelled" if cancelled else "failed"
            if job:
                failure = dict(ok=False, status=status, error=_error_text(exc))
                if cancelled and status == "running":
                    failure = dict(ok=True, status=status, hint="等待已取消，未确认客户端停止，可续等")
                recorded = job.update(context, failure)
                if not cancelled:
                    return recorded
            elif context:
                save_turn(context, done=status in jobs.FINAL)
        if cancelled:
            raise
        error = _pending(exc, cid)
        if job:
            error.update(task_id=job.id)
        return error


def _pending_turn(cid):
    pending = jobs.active(cid)
    saved = load_turn(cid)
    if pending or saved.get("managed_send") or (saved.get("question_hash") and not saved.get("observed_only")):
        error = dict(ok=False, status="failed", conversation_id=cid,
                     error="这个会话已有待收取的任务，请先用 doubao_wait 或 doubao_choose 处理")
        if pending:
            error["pending_task_id"] = pending.id
        return error


def tool_doubao_ask(question: str, timeout: int = 300,
                    conversation_id: str = "", cancel=None,
                    mode: str = "work", model: str = "", files=None,
                    env: str = "", permission: str = "", project: str = "",
                    restore: bool = False, background=False, request_id="", **options) -> dict:
    if not question.strip():
        return {"ok": False, "error": "请填写问题"}
    job = None
    if background or request_id:
        parameters = dict(question=question, conversation_id=conversation_id, mode=mode,
                          model=model, files=files, env=env, permission=permission, project=project, **options)
        job, fresh = jobs.reserve(parameters, request_id)
        if not fresh:
            return jobs.replay(job)
    if conversation_id:
        error = _pending_turn(conversation_id)
        if error:
            return job.update({}, error) if job else error

    def ask(db, cid):
        _progress({"phase": "正在发送"})
        answer = db.ask(question, timeout=0 if background else timeout, conversation_id=cid or None,
                        cancel_check=cancel, mode=None if cid else mode,
                        model=model or None, files=files or None, env=env or None,
                        permission=permission or None, project=project or None,
                        on_progress=_progress, **options)
        arts = getattr(db, "last_artifacts", None) or []
        env_now = getattr(db, "last_env", None)
        env_text = env_now.get("env") if isinstance(env_now, dict) else env_now
        cloud = "云电脑" in (env_text or "") or (not cid and env == "cloud")
        workdir = cloud_workdir(db.turn_context.get("conversation_id") or "") if cloud else None
        note = ("可用 doubao_cloud_get 取回云电脑产物" if cloud else
                "本轮结果在 artifacts 中" if arts and not answer else None)
        return dict(answer=answer, artifacts=arts, note=note, mode=mode if not cid else None,
                    model=model or None, env=env_now, cloud_workdir=workdir,
                    attachments=getattr(db, "last_attachments", None),
                    permission=getattr(db, "last_permission", None),
                    project=getattr(db, "last_project", None))
    return _turn(ask, conversation_id, restore, job=job)


def tool_doubao_wait(conversation_id: str = "", timeout: int = 600, cancel=None, task_id="") -> dict:
    def wait(db, cid):
        return db.wait_for_answer(conversation_id=cid or None, timeout=timeout,
                                  on_progress=_progress, cancel_check=cancel)
    return _turn(wait, conversation_id, resume=True, task_id=task_id)


def tool_doubao_choose(choice: str = "", timeout: int = 300, choices=None,
                       conversation_id="", panel_id="", cancel=None, task_id="") -> dict:
    if not choices and not choice:
        return {"ok": False, "error": "请传入 choice 或 choices"}
    def choose(db, cid):
        if cid:
            db.open_conversation(cid)
        if not cid or db.current_conversation().get("conversation_id") != cid:
            raise CDPError("无法确认目标会话，未选择")
        panel = db.choices()
        expected = panel_id or db.turn_context.get("panel_id")
        if not panel or not panel.get("choices"):
            raise CDPError("当前会话没有待选题目")
        actual = dict(question=panel.get("question", ""), step=panel.get("step", ""),
                      choices=panel["choices"], multi=bool(panel.get("multi")))
        if expected and expected != _panel_id(actual):
            raise NeedsChoice("题目已变化", conversation_id=cid, **actual)
        if cancel and cancel():
            raise CancelledError("选择前已取消")
        if choices:
            r = db.answer_choices(choices, timeout=timeout, on_progress=_progress,
                                  cancel_check=cancel, expected_panel=panel)
            picked = r["picked"]
        else:
            picked = [db.pick_choice(choice, cancel_check=cancel, expected_panel=panel)]
            r = db._wait_reply(timeout=timeout, on_progress=_progress, cancel_check=cancel)
        return dict(choice="｜".join("%s(%s)" % (p["picked"], p["mode"]) for p in picked),
                    answer=r["answer"], artifacts=r["artifacts"])
    return _turn(choose, conversation_id, resume=True, task_id=task_id)


def tool_doubao_conversations(limit: int = 20, keyword: str = "") -> dict:
    try:
        with client() as db:
            items = db.list_conversations(limit=limit, keyword=keyword)
            cur = db.current_conversation()
        return {
            "ok": True,
            "current_conversation_id": cur.get("conversation_id"),
            "count": len(items),
            "conversations": items,
        }
    except Exception as e:
        return {"ok": False, "error": _error_text(e), "hint": _hint(), **_shot_note()}


def tool_doubao_conversation() -> dict:
    try:
        with client() as db:
            conv = db.current_conversation()
        return {"ok": bool(conv.get("conversation_id")), **conv}
    except Exception as e:
        return {"ok": False, "error": _error_text(e), "hint": _hint(), **_shot_note()}


def tool_doubao_messages(conversation_id: str = "", limit: int = 30,
                         max_chars: int = 4000) -> dict:
    try:
        with client() as db:
            r = db.history(conversation_id=(conversation_id or None),
                           limit=limit, max_chars=max_chars)
        return {"ok": True, **r}
    except Exception as e:
        return {"ok": False, "error": _error_text(e), "hint": _hint(), **_shot_note()}


def tool_doubao_library(kind: str = "workbench", limit: int = 30,
                        keyword: str = "", restore: bool = True) -> dict:
    try:
        with client() as db:
            r = db.library(kind=kind, limit=limit, keyword=keyword,
                           restore=restore)
        return {"ok": True, **r}
    except Exception as e:
        return {"ok": False, "error": _error_text(e), "hint": _hint(), **_shot_note()}


def tool_doubao_ask_file(question: str, path: str, timeout: int = 600,
                         conversation_id: str = "", cancel=None, background=False, request_id="") -> dict:
    if not os.path.exists(path):
        return {"ok": False, "error": "指定路径不存在，请检查 path"}
    prompt = f"请读取这个本地路径：{os.path.abspath(path)}\n\n{question}"
    result = tool_doubao_ask(prompt, timeout, conversation_id, cancel,
                              mode="work", env="local", background=background, request_id=request_id)
    return dict(result, path=path) if result.get("ok") else result


def tool_doubao_cloud_get(conversation_id: str = "", path: str = "",
                           dest: str = "", timeout: int = 240,
                           max_bytes: int = None, cancel=None, **options) -> dict:
    try:
        with client() as db:
            cid = conversation_id.strip() or db.current_conversation().get("conversation_id")
            if not cid:
                return dict(ok=False, status="no_conversation", error="请指定云电脑会话")
            pending = _pending_turn(cid)
            if pending:
                return dict(pending, status="blocked")
            result = transfer(db, cid, path, dest, timeout, max_bytes,
                              cancel, lambda msg: _progress({"phase": msg}), pending=_pending, **options)
            if result.get("status") == "running":
                result["ok"] = True
            return result
    except CloudFetchError as exc:
        return dict(ok=False, status=exc.reason, error=str(exc), detail=exc.detail,
                    hint=exc.hint, conversation_id=conversation_id)
    except CancelledError:
        raise
    except Exception as exc:
        return _pending(exc, conversation_id)


def tool_doubao_models() -> dict:
    try:
        with client() as db:
            items = db.list_models()
            cur = db.current_model()
        return {"ok": bool(items), "current": cur, "count": len(items), "models": items}
    except Exception as e:
        return {"ok": False, "error": _error_text(e), "hint": _hint(), **_shot_note()}


def _route(args, cancel):
    with client() as db:
        return routing.choose(db.list_models(), **args)


def tool_doubao_status() -> dict:
    st = client().status()
    st["client_exe_exists"] = os.path.exists(CLIENT_EXE)
    health = st.get("health") or {}
    missing = health.get("missing_required") or []
    warnings = []
    if st.get("loading"):
        warnings.append("调试端口已接通，聊天界面仍在加载，请稍后再检查")
    elif st.get("cdp_alive") and not st.get("error") and health and not health.get("error"):
        if missing:
            warnings.append("关键界面节点缺失：%s。客户端可能刚改版，或页面还没加载好"
                            % "、".join(missing))
        if health.get("dialog"):
            warnings.append("界面上有弹窗挡着：%s"
                            % ((health["dialog"].get("text") or "")[:60]))
        if health.get("options_panel"):
            warnings.append("界面上有待选的选项面板，可用 doubao_choose 回答")
    st["selectors_ok"] = (not missing) if health and not health.get("error") else None
    st["isolated"] = instances.requires_verification()
    st["desktop"] = "background" if instances.background_desktop() else "interactive"
    st["desktop_verified"] = bool(instances.background_desktop() and st.get("cdp_alive"))
    if instances.background_desktop() and st.get("logged_in") is False:
        warnings.append("后台专用配置未登录，请在本机使用相同的端口和数据目录运行 --login")
    if st["isolated"] and not st.get("cdp_alive"):
        warnings.append("未确认指定实例的端口和窗口归属，未连接其他实例")
    st["warnings"] = warnings
    # 关键节点缺失（改版或没加载完）时不算可用，别让调用方白跑一趟
    st["usable"] = bool(st.get("cdp_alive") and st.get("has_input")
                        and st.get("logged_in") and st["selectors_ok"] and not st.get("error")
                        and not st.get("loading") and not health.get("dialog") and not health.get("options_panel"))
    st["server_version"] = SERVER_VERSION
    return st


def tool_doubao_launch(port=None, isolated=None, cancel=None, wait_ready=0):
    """Optionally wait for the *same* verified instance to finish cold startup."""
    if wait_ready and not instances.background_desktop():
        raise _InputError("等待就绪仅用于独立后台桌面，请先设置 --background-desktop")
    started = instances.launch(port, isolated=isolated, cancel=cancel)
    if not wait_ready or not started.get("ok"):
        return started
    result = dict(started, ok=False, usable=False)
    result.pop("msg", None)
    if (started.get("port") != port_number() or not started.get("desktop_verified")
            or not started.get("isolated")):
        raise CDPError("后台启动信息与配置不符，已停止")
    port = started["port"]
    identity = instances.verified_identity(port)
    if identity[0] != started.get("pid"):
        raise CDPError("启动后客户端进程已变化，请重新核验")
    deadline = time.monotonic() + wait_ready
    logged_out = 0
    while True:
        if cancel and cancel():
            raise CancelledError("已停止等待就绪，保留已启动的专用实例")
        status = tool_doubao_status()
        if instances.verified_identity(port) != identity or status.get("port") != port:
            raise CDPError("等待期间后台客户端已变化，请重新核验")
        if cancel and cancel():
            raise CancelledError("已停止等待就绪，保留已启动的专用实例")
        result["logged_in"] = status.get("logged_in")
        if status.get("usable") and status.get("desktop_verified") and result["logged_in"] is True:
            return dict(result, ok=True, usable=True, status="ready")
        health = status.get("health") or {}
        if health.get("dialog") or health.get("options_panel"):
            return dict(result, status="blocked", error="有对话框或待回答选项，已保留原窗口")
        logged_out = logged_out + 1 if result["logged_in"] is False and not status.get("loading") else 0
        if logged_out >= 3:
            return dict(result, status="login_required", error="专用实例需要登录，请在本机使用 --login")
        left = deadline - time.monotonic()
        if left <= 0:
            return dict(result, status="not_ready", error="等待结束，客户端尚未就绪，请稍后复查")
        time.sleep(min(1, left))


def _message_output(args, cancel, save=False):
    cid, aid = args.get("conversation_id"), args.get("answer_id")
    if args.get("task_id"):
        job = jobs.get(args["task_id"])
        if job.result["status"] != "done":
            return dict(ok=False, error="请先续等并收取任务结果")
        if (cid and cid != job.cid) or (aid and aid != job.context.get("answer_id")):
            return dict(ok=False, error="会话或消息 ID 与任务不匹配")
        cid, aid = job.cid, job.context.get("answer_id")
    if not cid or not aid:
        return dict(ok=False, error="缺少会话或助手消息 ID")
    with client() as db:
        db.open_conversation(cid)
        if save:
            # Older jobs may have completed at a stand-alone generation receipt.
            # Only follow a later media card in the very same question/answer group.
            if args.get("task_id") and turn.generation_notice(job.result.get("answer")):
                db._checked_conversation(cid)
                actual = turn.generated_answer(db._nodes(), job.context.get("question_id"), aid)
                db._checked_conversation(cid)
                if actual:
                    aid = actual
            return rich.save_media(db, cid, aid, args.get("dest",""), args.get("index",0),
                                   args.get("max_bytes",rich.DEFAULT_MEDIA_BYTES), cancel,
                                   kind_filter=args.get("kind"), reuse=args.get("_reuse", False),
                                   on_count=args.get("_on_count"))
        data = rich.collect_rich(db, cid, aid, expand=args.get("expand", True))
        return dict(data, ok=data["rich_status"]=="ok", conversation_id=cid, answer_id=aid)


def _recover_job(job, cid, timeout, cancel):
    """Match an uncertain receipt to an explicit conversation. Never send again."""
    if not cid or (job.cid and job.cid != cid):
        raise _InputError("恢复需要明确指定原任务会话，且不能与已知 ID 冲突")
    if (job.result["status"] not in ("dispatching", "send_unknown", "blocked")
            or job.context.get("confirmed") or not job.context.get("question_hash")):
        return dict(job.view(), hint="没有待核对的发送记录")
    pending = jobs.active(cid)
    if (pending and pending.id != job.id) or load_turn(cid).get("managed_send"):
        raise _InputError("这个会话已有其他待收取的任务")
    with client() as db:
        db.open_conversation(cid)
        db._checked_conversation(cid)
        if cancel and cancel():
            raise CancelledError("已取消核对")
        context = dict(job.context)
        visible, _ = turn.observe(context, db._nodes())
        db._checked_conversation(cid)
        if not (visible and context.get("confirmed") and context.get("question_id")):
            return dict(job.view(), ok=False, hint="原始提问、消息 ID 或会话不匹配，没有补发")
        context["conversation_id"] = cid
        job.update(context, dict(ok=True, status="running", question_id=context["question_id"]))
    return tool_doubao_wait(timeout=timeout, task_id=job.id, cancel=cancel)


def tool_doubao_task(task_id, action="get", timeout=8, cancel=None, conversation_id=""):
    """Cached reads never touch the UI. A refresh observes one verified turn."""
    if action == "forget":
        return jobs.forget(task_id)
    job = jobs.get(task_id)
    if action == "get" or job.result["status"] in jobs.FINAL:
        return job.view()
    if job.result["status"] == "dispatching":
        interrupted = jobs.replay(job)
        if action != "recover":
            return interrupted
    if action == "recover":
        return _recover_job(job, conversation_id, timeout, cancel)
    if not job.cid or not job.context.get("confirmed"):
        return dict(job.view(), hint="尚未确认发送，先检查会话记录，不要重复派发")
    if action == "refresh":
        return tool_doubao_wait(timeout=timeout, task_id=task_id, cancel=cancel)
    if action == "cancel":
        with client() as db:
            db.open_conversation(job.cid)
            db._checked_conversation(job.cid)
            if not turn.observe(job.context, db._nodes())[0] or not db.task_state().get("break_visible"):
                return dict(job.view(), stopped=False, hint="没有确认本轮正在生成，未点击停止，请先刷新")
            db._checked_conversation(job.cid)
            outcome = db.stop_generation()
            db._checked_conversation(job.cid)
            if outcome.get("stopped"):
                return job.update(job.context, dict(ok=True, status="cancelled", **outcome))
            return dict(job.view(), **outcome)
    raise _InputError("未知任务操作")


def _batch(args, cancel):
    items = args.get("tasks") or []
    if not items or not isinstance(items, list):
        raise _InputError("请提供任务列表")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
            raise _InputError("每项都需要 question")
    out = []
    for i, task in enumerate(items):
        if cancel and cancel():
            raise CancelledError("批量派发已取消，已发出的任务可在 doubao_tasks 中查看")
        params = dict(task, background=True)
        if args.get("request_id") and not params.get("request_id"):
            params["request_id"] = "%s/%d" % (args["request_id"], i)
        try:
            r = _invoke("doubao_ask", params, cancel)
        except CancelledError:
            raise
        except Exception as e:
            r = dict(ok=False, status="error", error=_error_text(e))
        out.append(r)
        if r.get("status") in ("blocked", "awaiting_choice", "send_unknown"):
            break
    ok = len(out) == len(items) and all(r.get("ok") for r in out)
    state = "submitted" if ok else "partial"
    if out[-1].get("status") in ("blocked", "awaiting_choice"):
        state = out[-1]["status"]
    return dict(ok=ok, status=state, results=out, remaining=len(items) - len(out))


def _compare(args, cancel):
    models = args.get("models")
    if not isinstance(models, list) or len(models) < 2 or any(
            not isinstance(m, str) or not m.strip() for m in models):
        raise _InputError("请提供至少两个不同的模型名称")
    models = [m.strip() for m in models]
    if len(set(models)) != len(models):
        raise _InputError("模型列表中有重复名称")
    shared = {k: args[k] for k in _compare_props if k != "request_id" and k in args}
    batch = _batch({"tasks": [dict(shared, model=m) for m in models],
                    "request_id": args.get("request_id")}, cancel)
    for i, result in enumerate(batch["results"]):
        result["requested_model"] = models[i]
        result.setdefault("model", models[i])
    batch["task_ids"] = [r["task_id"] for r in batch["results"] if r.get("task_id")]
    return batch


def _collect(args, cancel):
    ids = args.get("task_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(t, str) and t for t in ids):
        raise _InputError("请提供任务号列表")
    action = "refresh" if args.get("refresh", True) else "get"
    results = []
    for task_id in ids:
        if cancel and cancel():
            raise CancelledError("收取已取消，仍可用原任务号查询")
        try:
            result = _invoke("doubao_task", dict(task_id=task_id, action=action,
                                                timeout=args.get("timeout", 8)), cancel)
        except CancelledError:
            raise
        except Exception as e:
            result = dict(ok=False, status="error", task_id=task_id, error=_error_text(e))
        results.append(result)
        if action == "refresh" and result.get("status") in {"blocked", "awaiting_choice"}:
            break
    done = sum(r.get("status") == "done" for r in results)
    ok = len(results) == len(ids) and all(r.get("ok") for r in results)
    state = "done" if done == len(ids) else "running" if ok else "partial"
    if results[-1].get("status") in {"blocked", "awaiting_choice"}:
        state = results[-1]["status"]
    return dict(ok=ok, status=state, done=done, results=results, remaining=len(ids) - len(results))


def _history_tool(args, cancel, export=False):
    with client() as db:
        if export:
            return history_search.export_history(db, cancel=cancel, **args)
        return history_search.search(db, cancel=cancel, **args)


def _capabilities(args, cancel):
    with client() as db:
        return dict(ok=True, **capabilities.list_capabilities(db, cancel_check=cancel))


def _hint() -> str:
    return (
        "请确认：1) 豆包客户端在运行且开了 --remote-debugging-port=%d" % port_number() + "；"
        "2) 已登录；3) 主界面已加载（不是登录页）。"
        "可用 doubao_status 检查，或 doubao_launch 启动。"
    )


DISPATCH = {
    "doubao_smart": lambda a, c=None: smart.run(a, c, sys.modules[__name__]),
    "doubao_background_status": lambda a, c=None: background_status.report(tool_doubao_status, **a),
    "doubao_route": _route,
    "doubao_queue": lambda a, c=None: queueing.run(a, c, sys.modules[__name__]),
    "doubao_resume": lambda a, c=None: queueing.resume(a, c, sys.modules[__name__]),
    "doubao_doctor": _doctor,
    "doubao_ask": lambda a, c=None: tool_doubao_ask(
        a.get("question", ""), int(a.get("timeout", 300)),
        a.get("conversation_id", ""), c, a.get("mode", "work"),
        a.get("model", ""), a.get("files") or [],
        a.get("env", ""), a.get("permission", ""), a.get("project", ""),
        bool(a.get("restore", False)), a.get("background", False), a.get("request_id", ""),
        **{k: a[k] for k in (*_ABILITY, *_ROUTE, "verify_models", "allow_fast_fallback") if k in a}),
    "doubao_ask_file": lambda a, c=None: tool_doubao_ask_file(
        a.get("question", ""), a.get("path", ""), int(a.get("timeout", 600)),
        a.get("conversation_id", ""), c, a.get("background", False), a.get("request_id", "")),
    "doubao_cloud_get": lambda a, c=None: tool_doubao_cloud_get(
        a.get("conversation_id", ""), a.get("path", ""), a.get("dest", ""),
        int(a.get("timeout", 240)),
        int(a["max_bytes"]) if a.get("max_bytes") is not None else None, c,
        paths=a.get("paths"), cache=a.get("cache", True)),
    "doubao_cloud_cache_clear": lambda a,c=None: dict(ok=True, cleared_chunks=cloud_cache.clear_cache(
        conversation_id=a.get("conversation_id",""), older_than_days=a.get("older_than_days",0))),
    "doubao_sources": lambda a,c=None: _message_output(a,c),
    "doubao_media": lambda a,c=None: _message_output(a,c,save=True),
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
        a.get("choices") or [], a.get("conversation_id", ""), a.get("panel_id", ""), c, a.get("task_id", "")),
    "doubao_wait": lambda a, c=None: tool_doubao_wait(
        a.get("conversation_id", ""), int(a.get("timeout", 600)), c, a.get("task_id", "")),
    "doubao_status": lambda a, c=None: tool_doubao_status(),
    "doubao_launch": lambda a, c=None: tool_doubao_launch(port_number(a.get("port")), a.get("isolated"), c,
                                                          a.get("wait_ready", 0)),
    "doubao_tasks": lambda a, c=None: jobs.listing(a.get("limit",30),a.get("status","")),
    "doubao_task": lambda a, c=None: tool_doubao_task(a.get("task_id",""),a.get("action","get"),
                                                    int(a.get("timeout",8)), c, a.get("conversation_id","")),
    "doubao_batch": _batch,
    "doubao_compare": _compare,
    "doubao_collect": _collect,
    "doubao_capabilities": _capabilities,
    "doubao_search": _history_tool,
    "doubao_export": lambda a, c=None: _history_tool(a, c, export=True),
    "doubao_usage": lambda a, c=None: usage.report(**a),
}


_FLOWS = {"doubao_panel": "panel", "doubao_research": "research",
          "doubao_assets": "assets", "doubao_cloud_run": "cloud"}
for _tool, _flow in _FLOWS.items():
    DISPATCH[_tool] = lambda a, c=None, kind=_flow: workflows.run(kind, a, c, sys.modules[__name__])
CDP_TOOLS = set(DISPATCH) - set(_FLOWS) - {"doubao_tasks", "doubao_batch", "doubao_collect", "doubao_compare",
                             "doubao_usage", "doubao_queue", "doubao_resume", "doubao_background_status",
                             "doubao_smart"}
_INFLIGHT = set()
# ─────────────────────────── MCP stdio 协议 ───────────────────────────

# 多个工作线程会同时写 stdout，必须加锁，否则两行 JSON 会交错成废数据
_WRITE_LOCK = threading.Lock()

# 进度通知的默认节流间隔（秒）。客户端没给 progressToken 时完全不发。
PROGRESS_MIN_INTERVAL = 2.0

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
        if mid in _INFLIGHT:
            _CANCELLED.add(mid)


def _is_cancelled(mid) -> bool:
    with _CANCEL_LOCK:
        return mid in _CANCELLED


def _clear_cancelled(mid):
    with _CANCEL_LOCK:
        _CANCELLED.discard(mid)
        _INFLIGHT.discard(mid)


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
        self._last_value = -1
        self.started = time.monotonic()

    def update(self, seconds=None, message: str = "") -> bool:
        """发一条进度；返回是否真的发了（没 token / 被节流都返回 False）"""
        if self.token is None:
            return False
        now = time.monotonic()
        if now - self._last < self.min_interval:
            return False
        self._last = now
        secs = int(seconds if seconds is not None else now - self.started)
        secs = max(secs, self._last_value + 1)
        self._last_value = secs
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


def _record_activity(port, owner=None):
    if idle.record_activity(port, expected_owner=owner) and managed.seconds() is not None:
        try:
            managed.arm(managed.seconds(), port)
        except Exception:
            # A watcher failure must never turn a delivered answer into a retry.
            try:
                _log("后台计时器未就绪，已保留专用实例。下次窗口操作会重新检查。")
            except (OSError, ValueError, AttributeError):
                pass


@contextmanager
def _window(port, cancel=None):
    """Bind managed activity only after readiness checks, before actual window use."""
    owner = None

    def bind(previous, pid):
        nonlocal owner
        current = instances.verified_identity(port)
        if (previous is not None and current != previous) or current[0] != pid:
            raise CDPError("操作前专用客户端已变化，请重新核验")
        owner = current

    managed_mode = managed.seconds() is not None
    with window_lock(port, cancel):
        try:
            yield bind if managed_mode else None
        finally:
            if not managed_mode or owner is not None:
                _record_activity(port, owner)


def _managed_call(port, name, args, cancel, fn, bind):
    """Called under the same per-port lock as the operation. Never replay a send."""
    if name in {"doubao_doctor", "doubao_status", "doubao_cloud_cache_clear"} or (
            name == "doubao_task" and args.get("action") == "forget"):
        return fn(args, cancel)
    if name in {"doubao_ask", "doubao_ask_file"} and args.get("request_id") and jobs.has_request(args["request_id"]):
        # The normal handler verifies the digest and reads the original receipt.
        return fn(args, cancel)
    if name in {"doubao_wait", "doubao_choose", "doubao_task"} and args.get("task_id"):
        # Recheck under the lock: the first caller may have finished in the meantime.
        # Keep the handler's validation and interrupted-send recovery intact.
        job = jobs.get(args["task_id"])
        unconfirmed = job.result["status"] == "dispatching" or not job.cid or not job.context.get("confirmed")
        mismatch = name != "doubao_task" and args.get("conversation_id") and args["conversation_id"] != job.cid
        if job.result["status"] in jobs.FINAL or mismatch or (args.get("action") != "recover" and unconfirmed):
            return fn(args, cancel)
    if port != port_number() or (name == "doubao_launch" and args.get("isolated") is False):
        raise CDPError("托管模式只允许使用当前配置的独立后台实例")
    previous = win_listener.identity(port)
    if cancel and cancel():
        raise CancelledError("已取消，未派发新操作")

    if name == "doubao_launch":
        if previous is None and "wait_ready" not in args:
            args = dict(args, wait_ready=managed.COLD_READY_SECONDS)
        result = fn(args, cancel)
        if result.get("ok"):
            bind(previous, result.get("pid"))
        else:
            managed.track_slow_start(bind, previous, result, port)
        return result
    if previous is None:
        ready = tool_doubao_launch(port, True, cancel, wait_ready=managed.COLD_READY_SECONDS)
        if not (ready.get("ok") and ready.get("usable") and ready.get("desktop_verified")
                and ready.get("isolated") and ready.get("port") == port):
            managed.track_slow_start(bind, previous, ready, port)
            return dict(ready, ok=False)
        pid = ready.get("pid")
    else:
        pid = previous[0]
    if cancel and cancel():
        raise CancelledError("已取消，未派发新操作")
    bind(previous, pid)
    return fn(args, cancel)


def _invoke(name, args, cancel=None):
    fn = DISPATCH[name]
    if name == "doubao_smart" or _cached_call({"name": name, "arguments": args}):
        # smart.run takes its own lease only after plan and budget checks.
        return fn(args, cancel)
    if name not in CDP_TOOLS:
        if name == "doubao_queue" and args.get("action") in ("stage", "forget"):
            return fn(args, cancel)
        # Protect the time between window operations, including local file writes.
        with idle.lease(cancel):
            return fn(args, cancel)
    # A terminal job needs neither a live desktop nor an isolated-instance probe.
    if name in ("doubao_task", "doubao_wait") and args.get("task_id") and args.get("action") != "forget":
        job = jobs.get(args["task_id"])
        if job.result["status"] in jobs.FINAL and (not args.get("conversation_id")
                                                   or args["conversation_id"] == job.cid):
            return job.view()
    port = port_number(args.get("port") if name == "doubao_launch" else None)
    with _window(port, cancel) as bind:
        if bind is not None:
            return _managed_call(port, name, args, cancel, fn, bind)
        # CDP verifies the configured owner on every connection, including reconnects.
        return fn(args, cancel)


def _handle_tool_call(mid, params):
    """Run in a worker. All GUI operations use the same OS lock as the CLI."""
    try:
        record = _run_tool_call(mid, params)
    finally:
        _clear_cancelled(mid)
        _set_progress(None)
    # Once the reply is written a client can reuse the ID, even during slow I/O.
    if record and not _preview(record[0], params.get("arguments", {})):
        usage.record(*record)


def _run_tool_call(mid, params):
    name = params.get("name")
    args = params.get("arguments", {})
    model = ""
    modern = _modern(params)
    cancel = lambda: _is_cancelled(mid)
    started = time.monotonic()
    try:
        if not isinstance(name, str) or not isinstance(args, dict):
            _reply(mid, error={"code": -32602, "message": "工具名或参数格式不正确"})
            return
        if name not in DISPATCH:
            if modern:
                _reply(mid, error={"code": -32602, "message": "未知工具"})
            else:
                _reply(mid, {"content": [{"type": "text", "text": "未知工具"}], "isError": True})
            return
        if name in INPUT_SCHEMAS:
            _validate_args(name, args)
            if name == "doubao_ask":
                model = args.get("model", "")
        _log("call " + name)
        reporter = Progress((params.get("_meta") or {}).get("progressToken"))
        _set_progress(reporter)
        if cancel():
            raise CancelledError("请求已取消")
        out = _invoke(name, args, cancel)
        if out is None:
            out = {"ok": False, "error": "工具没有返回结果"}
    except CancelledError as e:
        _reply(mid, error={"code": -32800, "message": str(e)})
        return name, "cancelled", time.monotonic() - started
    except Exception as e:
        out = {"ok": False, "error": _error_text(e)}
    result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
              "isError": not out.get("ok", True)}
    if modern:
        result.update(_modern_result(structuredContent=out))
    _reply(mid, result)
    return (name, out.get("status", "done") if out.get("ok", True) else "failed",
            time.monotonic() - started, model)


MCP_PREFIX = "io.modelcontextprotocol/"
MODERN = "2026-07-28"
INFO = {"name": "doubao-client", "version": SERVER_VERSION}


def _modern(params):
    return (params.get("_meta") or {}).get(MCP_PREFIX + "protocolVersion") == MODERN


def _modern_result(**items):
    return dict(resultType="complete", _meta={MCP_PREFIX + "serverInfo": INFO}, **items)


def _preview(name, args):
    return name == "doubao_smart" and (not isinstance(args, dict) or args.get("action") != "run")


def _cached_call(params):
    name = params.get("name")
    args = params.get("arguments", {})
    return isinstance(args, dict) and (
        name in ("doubao_tasks", "doubao_usage", "doubao_background_status")
        or _preview(name, args)
        or (name == "doubao_task" and args.get("action", "get") == "get")
        or (name == "doubao_queue" and args.get("action") in ("list", "get"))
        or (name == "doubao_collect" and args.get("refresh") is False))


def _dispatch_request(req, pool, cache_pool=None):
    method, mid, params = req.get("method"), req.get("id"), req.get("params", {})
    if mid is None:
        if method == "notifications/cancelled" and isinstance(params, dict):
            rid = params.get("requestId")
            if type(rid) in (int, str):
                _mark_cancelled(rid)
        return
    if type(mid) not in (int, str) or not isinstance(method, str) or req.get("jsonrpc") != "2.0":
        _reply(None, error={"code": -32600, "message": "Invalid request"})
        return
    with _CANCEL_LOCK:
        duplicate = mid in _INFLIGHT
    if duplicate:
        # Never send a second reply carrying the original request's ID.
        _reply(None, error={"code": -32600, "message": "Duplicate request ID"})
        return
    if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
        _reply(mid, error={"code": -32602, "message": "Invalid params"})
        return
    meta = params.get("_meta", {})
    version = meta.get(MCP_PREFIX + "protocolVersion")
    modern = _modern(params)
    if method == "server/discover" or any(k in meta for k in (
            MCP_PREFIX+"protocolVersion", MCP_PREFIX+"clientCapabilities", MCP_PREFIX+"clientInfo")):
        if not isinstance(version, str) or not isinstance(meta.get(MCP_PREFIX+"clientCapabilities"), dict):
            _reply(mid, error={"code": -32602, "message": "Missing MCP request metadata"})
            return
        if not modern:
            # An invalid version token can be arbitrary input. Echo only date-shaped versions.
            data = {"supported": [MODERN]}
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
                data["requested"] = version
            _reply(mid, error={"code": -32022, "message": "Unsupported protocol version",
                               "data": data})
            return
    if method == "server/discover":
        _reply(mid, _modern_result(supportedVersions=[MODERN], capabilities={"tools": {}}))
    elif method == "initialize" and not modern:
        if "protocolVersion" in params and not isinstance(params["protocolVersion"], str):
            _reply(mid, error={"code": -32602, "message": "protocolVersion 需要 string"})
            return
        _reply(mid, {"protocolVersion": negotiate_protocol(params.get("protocolVersion")),
                     "capabilities": {"tools": {}}, "serverInfo": INFO})
    elif method == "tools/list":
        _reply(mid, _modern_result(tools=TOOLS) if modern else {"tools": TOOLS})
    elif method == "tools/call":
        with _CANCEL_LOCK:
            _INFLIGHT.add(mid)
        executor = cache_pool if cache_pool and _cached_call(params) else pool
        executor.submit(_handle_tool_call, mid, params)
    elif method == "ping" and not modern:
        _reply(mid, {})
    else:
        _reply(mid, error={"code": -32601, "message": "未知方法"})


def serve():
    _log(f"MCP stdio {SERVER_VERSION}, modern {MODERN}, legacy <= {LATEST_PROTOCOL}")
    # Waiting for the single CDP window must not starve local task/status reads.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="rpc") as pool, \
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="cache") as cache_pool:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except (ValueError, RecursionError):
                _reply(None, error={"code": -32700, "message": "Parse error"})
                continue
            if not isinstance(req, dict):
                _reply(None, error={"code": -32600, "message": "Invalid request"})
                continue
            _dispatch_request(req, pool, cache_pool)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes unknown tokens, which can be the user's entire prompt.
        self.print_usage(sys.stderr)
        self.exit(2, "命令行选项不正确，请用 --help 检查参数名称和组合\n")


def _cli_arguments(options):
    try:
        if options.args_file is not None:
            if not options.args_file.strip():
                raise _InputError("--args-file 需要非空的文件名")
            with open(options.args_file, encoding="utf-8-sig") as stream:
                raw = stream.read()
        elif options.args == "-":
            raw = sys.stdin.read().lstrip("\ufeff")
        else:
            raw = options.args if options.args is not None else "{}"
    except (OSError, UnicodeError):
        raise _InputError("无法读取参数，请检查文件路径、权限和 UTF-8 编码") from None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _InputError(f"参数需要合法 JSON，请检查第 {exc.lineno} 行第 {exc.colno} 列") from None
    except (ValueError, RecursionError):
        raise _InputError("无法解析 JSON，请检查数值长度和嵌套层数") from None


def cli():
    """Console and python -m entry point. With no options, start the stdio server."""
    parser = _Parser(prog="doubao-client-mcp", description="豆包桌面 MCP 服务", allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--version", action="version", version=SERVER_VERSION)
    actions.add_argument("--login", action="store_true",
                         help="本机专用实例首次登录，打开一个登录窗口，确认后切回独立桌面")
    actions.add_argument("--ensure-background", action="store_true",
                         help="按需启动或复用专用后台，等待登录和输入区就绪，绝不自动打开登录窗口")
    actions.add_argument("--stop-background", action="store_true",
                         help="仅请求空闲的专用后台实例正常退出，不操作主实例")
    actions.add_argument("--release-if-idle", type=int, metavar="SECONDS",
                         help="只检查一次。空闲达到指定秒数后请求专用后台正常退出")
    parser.add_argument("--idle-seconds", type=int, metavar="SECONDS",
                        help="托管模式的空闲秒数，或仅在普通后台 stdio 服务存活期间检查")
    parser.add_argument("--background-desktop", action="store_true",
                        help="使用 Windows 独立桌面和专用配置，默认端口 9444")
    parser.add_argument("--managed-background", action="store_true",
                        help="Windows 专用后台按需启动，默认空闲 1800 秒后正常退出，适用于单次命令和 stdio")
    actions.add_argument("--list-tools", action="store_true", help="输出工具 JSON Schema")
    actions.add_argument("--call", metavar="TOOL", help="调用一个工具，返回 JSON")
    params = parser.add_mutually_exclusive_group()
    params.add_argument("--args", metavar="JSON", help="JSON 对象，或 - 从标准输入读取 UTF-8 JSON")
    params.add_argument("--args-file", metavar="FILE", help="从 UTF-8 JSON 文件读取参数")
    options = parser.parse_args()
    if options.call is None and (options.args is not None or options.args_file is not None):
        parser.exit(2, "--args 或 --args-file 需要与 --call 一起使用\n")
    checking_idle = (options.managed_background or options.idle_seconds is not None
                     or options.release_if_idle is not None)
    if checking_idle:
        try:
            instances.background_desktop()
        except ValueError as exc:
            parser.exit(2, _error_text(exc) + "\n")
    if (options.background_desktop or options.managed_background or options.ensure_background
            or options.release_if_idle is not None):
        os.environ["DOUBAO_DESKTOP"] = "background"
    if checking_idle:
        try:
            port_number()
        except ValueError as exc:
            parser.exit(2, _error_text(exc) + "\n")
    if options.managed_background:
        if sys.platform != "win32":
            parser.exit(2, "--managed-background 仅支持 Windows 独立后台桌面\n")
        if options.idle_seconds is not None and (options.idle_seconds <= 0 or options.stop_background
                                                 or options.release_if_idle is not None):
            parser.exit(2, "托管空闲秒数必须为正整数，不能与单次退出检查或停止命令一起使用\n")
    elif options.idle_seconds is not None:
        if (options.idle_seconds <= 0 or options.call is not None or options.list_tools
                or options.login or options.stop_background or options.ensure_background
                or options.release_if_idle is not None or sys.platform != "win32"
                or os.getenv("DOUBAO_DESKTOP", "").strip().lower() != "background"):
            parser.exit(2, "--idle-seconds 仅用于 Windows 独立后台 stdio 服务，需要正整数秒数\n")
    if options.release_if_idle is not None and options.release_if_idle <= 0:
        parser.exit(2, "--release-if-idle 需要正整数秒数\n")
    timeout = (options.idle_seconds or managed.DEFAULT_SECONDS) if options.managed_background else None
    with managed.session(timeout):
        return _run_cli(options)


def _run_cli(options):
    if options.login or options.stop_background or options.ensure_background or options.release_if_idle:
        from . import lifecycle
        try:
            if options.release_if_idle:
                out = idle.release_if_idle(options.release_if_idle)
            elif options.ensure_background:
                wait = managed.COLD_READY_SECONDS if options.managed_background else 60
                out = _invoke("doubao_launch", {"wait_ready": wait})
            else:
                out = lifecycle.manage(options.login)
                if options.login and out.get("ok") and managed.seconds() is not None:
                    with window_lock(port_number()):
                        _record_activity(port_number())
        except Exception as exc:
            out = {"ok": False, "error": _error_text(exc)}
        print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
        if not out.get("ok"):
            raise SystemExit(1)
        return
    if options.list_tools:
        print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
        return
    if options.call is None:
        with idle.watch(None if options.managed_background else options.idle_seconds):
            serve()
        return
    name = options.call
    started = time.monotonic()
    model = ""
    args = {}
    try:
        if name not in DISPATCH:
            raise _InputError("未知工具，请用 --list-tools 查看工具名称")
        args = _cli_arguments(options)
        _validate_args(name, args)
        if name == "doubao_ask":
            model = args.get("model", "")
        out = _invoke(name, args)
    except Exception as exc:
        out = {"ok": False, "status": "error", "error": _error_text(exc)}
    print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
    if name in DISPATCH and not _preview(name, args):
        usage.record(name, out.get("status", "done") if out.get("ok", True) else "failed",
                     time.monotonic() - started, model)
    if not out.get("ok", True):
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
