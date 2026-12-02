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
  doubao_conversations(limit, keyword)   列出侧边栏会话（拿 conversation_id）
  doubao_conversation()                  当前正在哪个会话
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
import subprocess

# stdio 必须固定 UTF-8：Windows 上按区域设置可能退化成 GBK，
# 豆包的回复里带 emoji 或生僻符号时会直接 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from .cdp_client import DoubaoCDP, CDPError, DEFAULT_CDP_PORT, CLIENT_EXE


# ─────────────────────────── 工具定义 ───────────────────────────

TOOLS = [
    {
        "name": "doubao_ask",
        "description": (
            "向豆包客户端提问并获取回答。豆包拥有联网检索、文件处理、"
            "图片视频生成、操作浏览器与桌面软件等能力，"
            "适合处理需要多步执行或需要访问本机的复杂任务。"
            "传 conversation_id 可在指定会话里继续提问（保留该会话上下文），"
            "不传则在当前会话里发；返回值会带上本次所在的 conversation_id，"
            "下一轮把它传回来即可连续对话。"
            "注意：本工具是同步阻塞实现，调用期间服务端不处理其他请求；"
            "单次可能耗时几十秒到几分钟，接入方必须放宽请求超时。"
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
            "注意：同步阻塞，读目录/分析图片实测 3–5 分钟，接入方超时建议不少于 600 秒。"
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
        "name": "doubao_status",
        "description": "检查豆包客户端是否可调用（CDP 端口、登录态、输入框是否就绪）",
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

def tool_doubao_ask(question: str, timeout: int = 300,
                    conversation_id: str = "") -> dict:
    try:
        with DoubaoCDP() as db:
            ans = db.ask(question, timeout=timeout,
                         conversation_id=(conversation_id or None))
            conv = db.current_conversation()
        return {
            "ok": True,
            "answer": ans,
            "conversation_id": conv.get("conversation_id"),
            "conversation_title": conv.get("title"),
        }
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint()}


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
        return {"ok": False, "error": str(e), "hint": _hint()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint()}


def tool_doubao_conversation() -> dict:
    try:
        with DoubaoCDP() as db:
            conv = db.current_conversation()
        return {"ok": bool(conv.get("conversation_id")), **conv}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint()}


def tool_doubao_ask_file(question: str, path: str, timeout: int = 600,
                         conversation_id: str = "") -> dict:
    if not os.path.exists(path):
        return {"ok": False, "error": f"路径不存在: {path}"}
    prompt = f"请读取这个本地路径：{path}\n\n{question}"
    try:
        with DoubaoCDP() as db:
            ans = db.ask(prompt, timeout=timeout,
                         conversation_id=(conversation_id or None))
        return {"ok": True, "answer": ans, "path": path}
    except CDPError as e:
        return {"ok": False, "error": str(e), "hint": _hint()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "hint": _hint()}


def tool_doubao_status() -> dict:
    st = DoubaoCDP().status()
    st["client_exe_exists"] = os.path.exists(CLIENT_EXE)
    st["usable"] = bool(st.get("cdp_alive") and st.get("has_input") and st.get("logged_in"))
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


DISPATCH = {
    "doubao_ask": lambda a: tool_doubao_ask(
        a.get("question", ""), int(a.get("timeout", 300)),
        a.get("conversation_id", "")),
    "doubao_ask_file": lambda a: tool_doubao_ask_file(
        a.get("question", ""), a.get("path", ""), int(a.get("timeout", 600)),
        a.get("conversation_id", "")),
    "doubao_conversations": lambda a: tool_doubao_conversations(
        int(a.get("limit", 20)), a.get("keyword", "")),
    "doubao_conversation": lambda a: tool_doubao_conversation(),
    "doubao_status": lambda a: tool_doubao_status(),
    "doubao_launch": lambda a: tool_doubao_launch(int(a.get("port", DEFAULT_CDP_PORT))),
}


# ─────────────────────────── MCP stdio 协议 ───────────────────────────

def _send(obj: dict):
    data = json.dumps(obj, ensure_ascii=False)
    sys.stdout.write(data + "\n")
    sys.stdout.flush()


def _reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    _send(msg)


def _log(text: str):
    """日志走 stderr，不污染 stdout 的 JSON-RPC 流"""
    sys.stderr.write(f"[doubao-mcp] {text}\n")
    sys.stderr.flush()


def serve():
    _log("MCP server starting (stdio)")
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

        # 通知类（无 id）
        if mid is None:
            continue

        if method == "initialize":
            # 回显客户端请求的协议版本：本服务只暴露 tools，各版本差别不影响功能。
            # 固定返回旧版本会让严格校验的客户端直接断开。
            proto = (params.get("protocolVersion") or "").strip() or "2024-11-05"
            _reply(mid, {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "doubao-client", "version": "1.1.0"},
            })
        elif method == "tools/list":
            _reply(mid, {"tools": TOOLS})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            fn = DISPATCH.get(name)
            if not fn:
                _reply(mid, {"content": [{"type": "text",
                                          "text": f"未知工具: {name}"}],
                             "isError": True})
                continue
            _log(f"call {name} {json.dumps(args, ensure_ascii=False)[:200]}")
            try:
                out = fn(args)
            except Exception as e:
                out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            text = json.dumps(out, ensure_ascii=False, indent=1)
            _reply(mid, {
                "content": [{"type": "text", "text": text}],
                "isError": not out.get("ok", True),
            })
        elif method == "ping":
            _reply(mid, {})
        else:
            _reply(mid, error={"code": -32601, "message": f"未知方法: {method}"})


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
        out = fn(args)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    serve()


if __name__ == "__main__":
    cli()
