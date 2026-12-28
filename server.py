# -*- coding: utf-8 -*-
"""兼容入口：`python server.py` 和既有 mcp 配置里的 server.py 路径继续可用。

实际实现已移入 doubao_client_mcp 包，pip 安装的是那部分。
"""
from doubao_client_mcp.server import (  # noqa: F401
    TOOLS,
    DISPATCH,
    serve,
    cli,
    tool_doubao_ask,
    tool_doubao_ask_file,
    tool_doubao_cloud_get,
    tool_doubao_conversations,
    tool_doubao_conversation,
    tool_doubao_status,
    tool_doubao_launch,
)

if __name__ == "__main__":
    cli()
