# 贡献指南

欢迎一起改。这个项目最大的维护成本是**跟着豆包客户端改版修选择器**，任何一条能减少
下次失效的工作都值得提 PR。

## 适合上手的方向

| 方向 | 说明 |
|---|---|
| 选择器适配 | 新版客户端改了 `data-testid` 或 DOM 结构，回复取不到 / 取错 |
| 长任务句柄 | 协议层已并发，但调用方仍要等整段回复。可接入 Tasks 扩展，改成任务句柄 + 轮询，避免长任务撞客户端超时 |
| 跨平台 | 只在 Windows 验证过；macOS / Linux 的客户端路径、启动方式都还没做 |
| 稳定性 | 发送失败、回复为空、CDP 断连的诊断信息可以更具体 |
| 文档与测试 | 新的边界用例、错误提示、使用说明 |

## 开发环境

- Windows 10/11（当前唯一验证过的平台）
- Python 3.10+，`pip install -r requirements.txt`
- 豆包桌面客户端，需带 `--remote-debugging-port=9222` 启动
- 代码位置：实现都在 `doubao_client_mcp/`（`server.py` 是 MCP 服务端，`cdp_client.py` 是 CDP 客户端）；
  根目录的 `server.py`、`cdp_client.py` 只是兼容入口，改代码请改包内的文件
- 调试时建议直接用命令行跑，不要每次都配 MCP 客户端：

```bash
python server.py --list-tools
python server.py --call doubao_status --args "{}"
python server.py --call doubao_ask --args "{\"question\":\"你好\"}"
```

## 提交前必须通过

```bash
python audit.py                 # 必须 0 命中
python audit_selftest.py        # 8/8，验证审计规则本身没坏
python tests/test_extract.py    # 回复文本清洗
python tests/test_select.py     # 回复节点选取（不需要开客户端）
python tests/test_mcp_stdio.py  # 协议冒烟
```

需要真发消息的端到端测试默认关闭，手动开：

```bash
set DOUBAO_E2E=1 && python tests/test_e2e.py
```

## 不要提交

- `mcp.local.json`（本机路径）、`audit.words.local.txt`（本机敏感词）、`_backup/`
- 任何真实机器名、设备 ID、账号、手机号、内网 IP、个人目录路径
- 截图里的会话内容

`audit.py` 会扫这些模式；新增文件后跑一遍再提。

## 改选择器的约定

1. **不要用「取最长文本」这种兜底**。实测 `[data-testid*="message"]` 会命中整个会话容器
   （`message-list`），页面滚动时会把历史对话当成回复返回。
2. 优先锚定 `[data-testid="message_text_content"]`，缺失再退化到 `message_content`，
   最后才用模糊匹配，并显式排除 `message-list`、`message_action_bar`。
3. 本轮回复的判定以**提问气泡**为锚点：找文本等于本次提问的节点，只取 DOM 顺序在其之后的。
   找不到提问气泡就报错，不要返回旧回答。
4. 改了选取逻辑，就在 `tests/test_select.py` 里加一条用例，尤其是「只有旧问答、没有本轮提问
   → 必须返回空」这类反例。

## 报 Bug 请带上

- 豆包客户端版本（设置 → 关于）和 Windows 版本
- `python server.py --call doubao_status --args "{}"` 的完整输出
- 复现步骤，以及服务端 stderr 里的报错
- 如果是「取不到回复 / 取到旧回复」，附一条脱敏后的 DOM 片段（`message_text_content` 附近）

## 发布新版本

包在 PyPI 上叫 [`doubao-client-mcp`](https://pypi.org/project/doubao-client-mcp/)，发布流程：

```bash
# 1. 改 doubao_client_mcp/__init__.py 和 pyproject.toml 里的版本号
# 2. 构建
python -m build --sdist --wheel
# 3. 校验后上传（需要 .pypirc 里的 API token）
python -m twine check dist/*
python -m twine upload dist/*
# 4. 在 GitHub 打同名 tag 的 Release，写变更说明
```

发布前跑一遍「提交前必须通过」的全部命令。PyPI 上同一版本号只能传一次，传错了只能升版本号重发。

## PR

- 一个 PR 只做一件事，标题写清楚改的是哪一层（选择器 / 协议 / 文档 / 测试）
- 说明「怎么验证的」：跑了哪些命令、在哪个客户端版本上试的
- 不要求签名、不要求 CLA；合并后按 MIT 发布
