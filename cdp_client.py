# -*- coding: utf-8 -*-
"""兼容入口：保留 `from cdp_client import DoubaoCDP` 的旧写法。

实际实现位于 doubao_client_mcp.cdp_client。
"""
from doubao_client_mcp.cdp_client import *  # noqa: F401,F403
from doubao_client_mcp.cdp_client import (  # noqa: F401
    CDPError,
    CLIENT_EXE,
    DEFAULT_CDP_PORT,
    DoubaoCDP,
)
