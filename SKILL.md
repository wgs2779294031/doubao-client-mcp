---
name: doubao-client
description: 调用本机豆包桌面客户端的对话能力。当需要豆包的多步任务执行、联网检索、文件读写、图片视频生成，或需要读取本机文件/目录时使用。通过 CDP 控制客户端，保留完整的本地文件访问能力。
---

# 调用豆包客户端

把豆包桌面客户端封装成 MCP 工具，供任意支持 MCP 的智能体调用。

## 为什么必须走客户端

官方没有开放个人版 API；直接调网页端接口会被平台风控拒绝（错误码 `710022004`）。
本项目只在真实客户端里完成输入和发送，不构造 HTTP 请求、不碰账号体系。

**同时，只有客户端能读本机文件。** 网页版跑在云电脑沙箱里，给路径也读不到。

## 前置条件

豆包客户端必须带 CDP 端口启动。

**推荐做法**：桌面快捷方式的「目标」框末尾加参数：

```
"...\Doubao\Application\Doubao.exe" --remote-debugging-port=9222
```

双击图标即自动开启，无需其他操作。

**手动启动**：

```powershell
"...\Doubao\Application\app\Doubao.exe" `
  --remote-debugging-port=9222
```

**不要加 `--remote-allow-origins=*`**。连接时已用 `suppress_origin=True` 抑制 `Origin` 头；
Chromium 只校验带 `Origin` 的连接。加上这个参数反而会让浏览器里的网页也能连本机 CDP 端口。

**关键限制**：Chromium 单实例。若客户端已在运行但没开 CDP，
带参数再启动无效（新进程把参数传给旧实例后退出）。
**必须先完全退出，再带参数启动。**

正常安装的机器不会有开机自启动，只需维护桌面快捷方式。

## 工具

### doubao_ask

```json
{"question": "要问的问题", "mode": "work", "model": "可选，如 豆包 2.1 Pro", "files": ["可选，本地文件绝对路径"], "env": "local 或 cloud", "permission": "ask / auto / all", "project": "可选，项目名前缀", "timeout": 300, "conversation_id": "可选，形如 384xxxxxxxxxxxxxx", "restore": "可选，true 则跑完自动切回原会话"}
```

普通提问。适合需要豆包联网检索、多步执行、调用它自己的技能时。

耗时：简单问题 10–30 秒，复杂任务 2–10 分钟。`timeout` 按任务复杂度给。

`mode` 决定新建哪种会话：默认 `work`（工作模式/办公任务，带文档编辑器、右侧产物面板、
本机文件权限），`chat` 是普通对话。传了 `conversation_id` 时 `mode` 被忽略——
既有会话的类型是自带的。

`model` 可选，按前缀匹配模型菜单项；选不中会明确报错，不会静默换模型。
模型是**按会话**生效的，改这一条不影响其他会话。可选值先调 `doubao_models` 拿。

传 `conversation_id` 就先切到那个会话再问，原会话上下文保留；不传就按 `mode` 新建。
返回值里带 `conversation_id` 和 `conversation_title`，下一轮原样传回来即可连续对话。

`files` 可选，本地文件绝对路径数组，发送前先当附件挂到输入框（图片、PDF、Word、Excel、
md、代码等）。和 `ask_file` 的区别：这是**真的把文件发进对话**，`ask_file` 只是把路径
写进问题让豆包自己去读。

`env` / `permission` / `project` 可选，只在新建时生效（传了 `conversation_id` 就忽略）：
`env` 是执行环境（local 本地电脑 / cloud 云电脑 / 设备名）；云电脑实测胶囊 1.7 秒就切过去，
任务真的在云端跑，不是只有个菜单项；
`permission` 是文件与联网权限（ask 始终询问 / auto 按需确认 / all 全部允许）；
`project` 把任务归到某个项目下（按名字前缀匹配）。落完会回读胶囊文本校验，不一致直接报错。

**产物回传**：工作模式会把文件写在本机 `~\Doubao\chats\<日期>\new-chat[-N]\`，返回值里
`artifacts` 给每个新文件的 `path` / `size` / `mtime`，同目录时 `artifact_dir` 给目录。
只收本次任务开始之后落盘的文件，面板上残留的旧产物和别的会话当天写的文件都不算。
要接着处理产物，直接拿这个路径。

**云电脑的产物用 `doubao_cloud_get` 取回**：云端工作目录是 `/home/user/Doubao/chats/<会话ID>`
（比本地少一层日期），文件在豆包那边、不在本机磁盘，所以 `artifacts` 一定是空的。
返回值里 `cloud_workdir` 给出云端目录，`note` 也会写明。取文件用
`doubao_cloud_get(conversation_id=..., path=...)`：它在这个云会话里追问云端终端，
让豆包把文件 `base64` 贴回正文，本地解码、校验 sha256 后存到 `~/Doubao/cloud/<会话ID>/<文件名>`。
`path` 留空先列云端目录。注意云端沙箱闲置会被回收，隔夜旧文件可能已经没了（返回 `status: not_found`）。

**长任务**：工作模式常见 3–6 分钟，而且聊天区可能一直没正文（它把结果直接写进文件）。
`ask` 超时不会报失败，而是返回 `{"ok": false, "status": "running", "progress": …, "conversation_id": …}`；
拿这个 `conversation_id` 调 `doubao_wait` 接着等，别重发问题（重发会在同一会话里再问一遍）。

**进度通知**：等的时候不想干瞪眼，就在 `tools/call` 里带 `params._meta.progressToken`
（随便给个字符串或数字）。`doubao_ask` / `doubao_wait` / `doubao_choose` 会每 2 秒推一条
`notifications/progress`，`progress` 是已等秒数、`total` 是该次 `timeout` 秒，
`message` 是界面上读到的阶段文本（读不到就写「已等 N 秒」）。
不给 token 就一条都不发，所以老客户端不受影响。
`doubao_status` 里带 `server_version`，可以确认对面跑的是哪一版。

**多会话并行**：一个会话在跑的时候，可以切到另一个会话继续派活，原任务不会被打断
（实测 A 写 2000 字散文期间，B 会话 26.8 秒答完；回来 `doubao_wait` 收齐 A 的 2058 字）。
但界面动作始终串行——只有一个窗口，聚焦、输入、回车要排队。
切走之后原任务没有进度可看，中途弹选项面板也没人答，得定期回来 `doubao_choose`。

**弹窗会提前返回**：界面出现模态弹窗（登录失效、确认框等，`role=alertdialog` / `dialog`）时，
`ask` / `wait` / `choose` 不会傻等到超时，而是返回 `status="blocked"` + `dialog: {text, buttons}`；
需要去客户端窗口把弹窗点掉，再用 `doubao_wait(conversation_id=...)` 接着等。
`doubao_wait` 途中遇到选项面板也会返回 `status="awaiting_choice"` + `choices`。

**出错会带现场截图**：返回 `ok:false` 并且有 `screenshot` 字段时，那是出错瞬间的窗口截图绝对路径
（默认在系统临时目录 `doubao-mcp-shots/`，环境变量 `DOUBAO_MCP_SHOT_DIR` 可改）。
CDP 连接要是半路断了，只读调用会自动重连重试一次，不用手动重来。

### doubao_conversations

```json
{"limit": 20, "keyword": "可选，按标题过滤"}
```

列出侧边栏里的会话，返回 `conversation_id` + 标题。用来找要接续的那个会话。
只读，不会切换界面；只覆盖侧边栏已加载的部分，不保证含全部历史。

### doubao_conversation

查当前打开的是哪个会话，返回 `conversation_id` 和标题。只读。

### doubao_models

```json
{}
```

列出模型菜单里的可选模型（实测 17 个，带价格倍率标签）。会短暂打开再关闭菜单，不发消息。
拿到的名字可以直接传给 `doubao_ask` 的 `model`，按前缀匹配即可（写「豆包 2.1 Pro」就够）。

### doubao_ask_file

```json
{"question": "关于这个路径要问什么", "path": "C:\\绝对路径", "timeout": 600}
```

**这是最有价值的工具。** 传路径给豆包，它自己去读，不用你先上传或编码文件。

- 支持目录（会列出并逐个分析）
- 支持单个文件
- 图片、PDF、Word、Excel、代码都能读

### doubao_cloud_get

```json
{"conversation_id": "云电脑会话 ID（可省，用当前会话）", "path": "云端文件路径；留空则列目录", "dest": "可选，本地保存目录", "timeout": 240, "max_bytes": 200000}
```

取回云电脑（`env="cloud"`）会话里的产物文件。只能在云电脑会话里用：本地会话返回 `status: not_cloud`。

- `path` 留空（或以 `/` 结尾）→ 列云端目录，返回 `files: [{size, path}, ...]`
- `path` 给文件（绝对路径，或相对云电脑工作目录 `/home/user/Doubao/chats/<会话ID>`）→
  取回并校验，返回 `local_path` / `size` / `sha256` / `verified: true` / `chunks`
- 默认存 `~/Doubao/cloud/<会话ID>/<文件名>`，`dest` 可指定保存目录
- 小文件一条追问（约 15–60 秒）；大文件按 120 行一段逐段要（每段约 6.8KB、约 1.5–2 分钟，59.8KB 实测 9 段约 16 分钟），默认上限 200KB（`max_bytes`）
- 沙箱闲置会被回收：过期取不到回 `status: not_found`，需要在云端重新生成文件
- 云端任务还在跑时返回 `status: running`；它反问澄清时返回 `awaiting_choice`，用 `doubao_choose` 选完再重试

### doubao_choose

```json
{"choice": "2 或 \"1,3\"（多选）；都对不上时整串当自定义描述", "timeout": 300,
 "choices": "可选，数组。一次答完整套问卷，每题一项，多选写 \"1,3\""}
```

工作模式反问澄清时会弹一张选项卡片。`doubao_ask` 遇到它不会干等，而是返回
`status=awaiting_choice` + `question` + `choices`（带 `multi` 和 `step`）。
用这个工具选：`choice` 传序号或标题前缀，多选用逗号分隔。选完自动等任务跑完。

注意：单选点一下就直接发出，没有确认按钮；多选（问卷形式，如「3 / 4」）勾完要点「下一个」。
可能连着弹好几题，每轮都会返回 `awaiting_choice`，接着选就行；
也可以把整套答案塞进 `choices` 数组一次答完，答案不够时会把剩下的题原样交回来，不会瞎填。
选项全都对不上时，`choice` 会被填进面板底部的「自定义描述」输入框直接提交。

### doubao_messages

```json
{"conversation_id": "可选，不传就导当前会话", "limit": 30, "max_chars": 4000}
```

把会话历史导成文本：`messages` 里每条是 `{role, text, message_id, kind, from}`，
按时间顺序，`role` 是 `user` 或 `assistant`。只读，不发消息。

- `limit` 取最近多少条，默认 30，传 `0` 全量
- `max_chars` 单条最多保留多少字，默认 4000，传 `0` 不截断
- 返回里 `complete` 表示扫到没扫到底，`skipped` 是没有正文的过程块数量

长会话是虚拟列表，会滚动扫描（70 条约 30 秒）；滚远被客户端卸载正文的老消息，
会从页面数据里把原文取回来，不会缺。

### doubao_library

```json
{"kind": "workbench | skill | plugin | partner", "limit": 30, "keyword": "可选", "restore": true}
```

读客户端功能页的清单：工作台、技能商店、插件、工作伙伴。
`items` 每条是 `{name, category, desc, extra}`，`extra` 里是「已使用 X 万次 / 安装 / 连接」这类元信息。

- `kind` 默认 `workbench`
- `limit` 默认 30，传 `0` 全量；`keyword` 在名字+简介+分类里匹配
- `restore` 默认 `true`，读完自动切回原页面

实测条数：工作台 22、技能 97、插件 66；`partner` 当前账号下页面本身是空的。

### doubao_wait

```json
{"conversation_id": "可选，不传就等当前会话", "timeout": 600}
```

等一个还在跑的任务收尾，**不发新消息**。`doubao_ask` 返回 `status=running` 时用它接着等，
跑完返回 `status=done` + `answer` + `artifacts`；还在跑就返回 `status=running`，可以再等一次。

### doubao_status

检查可用性：CDP 端口、登录态、输入框是否就绪。返回里 `usable: true` 才表示能调用。
还会做界面自检：`health.selectors`（7 个关键节点的命中数）、`health.missing_required`
（缺了哪些必需节点；缺了 `usable` 直接为 false）、`health.dialog` / `health.options_panel`
（现在有没有弹窗或选项面板挡着），`warnings` 用一句话总结。
`server_version` 告诉你对面跑的是哪一版。

### doubao_launch

启动客户端并开 CDP 端口。

## 使用要点

**1. 调用前先查 status**

```
doubao_status()  →  usable: true
```

`usable: false` 时看返回的 `page_url`、`logged_in`、`has_input` 判断卡在哪一步。

**2. 长任务要给足 timeout**

豆包做多步任务时会显示“共用时 X 分 X 秒”的执行过程。读目录、分析图片这类任务实测 3–5 分钟。
建议：普通问答 300，文件/目录分析 600，复杂任务 900。

**3. 界面动作串行，任务可重叠**

每次 `ask` 都在当前聊天窗口发消息，点击/输入/回车要排队，别指望两个任务同时打字；
但任务发出去后在豆包那边继续跑，可以切到别的会话干别的（见上面「多会话并行」），
用 `doubao_wait` 收结果。窗口最小化时也能调用，任务期间窗口不会被弹出来。

**4. 豆包会自己调工具**

它可能执行 shell、读文件、联网搜索。返回的文本里会带执行过程（“我先看看这个目录里有什么”“识别 PNG 图片文件”），这是正常现象，说明它真的在干活。

## 已知限制

| 项 | 说明 |
|---|---|
| 依赖客户端运行 | 客户端关了就用不了 |
| 需要 CDP 端口 | 客户端必须带 `--remote-debugging-port` 启动 |
| 指定会话 | 传 `conversation_id` 可切过去再发；侧边栏没有的会话走 `Page.navigate` 兜底，失败会报超时 |
| 不能读历史正文 | `doubao_conversations` 只给标题和 ID；正文用 `doubao_messages` 导（能导出，长会话要滚动扫描，慢一点） |
| 不新建会话 | 多次调用累积在同一串上下文里 |
| 附件 | `files` 能真发附件；回复里的图片/卡片仍拿不到，只能靠工作模式回传落盘文件 |
| 不能切模型/开关 | 模型可以挑（`model`），深度思考、联网开关跟随客户端当前设置 |
| 无流式 | 只能等整段回复；回复里的图片/卡片不会返回 |
| 取消≠撤回 | 取消会先点停止按钮（有 testid，认得准）、找不到再发 Esc；停没停以返回的 `stopped` 为准，已生成的部分拿不到。任务开工前的工具执行阶段界面上没有停止按钮，这段窗口无从停止 |
| 工作模式会反问 | 需求太笼统时它会反问澄清，`ask`/`wait` 会返回 `status=awaiting_choice` + 选项，用 `doubao_choose` 选 |
| 模态弹窗挡路 | 登录失效、确认框这类弹窗出现时返回 `status=blocked` + `dialog`，得人去客户端点掉，再 `doubao_wait` 接着等 |
| 工具排队 | 协议层可并发（长任务不再堵住 tools/list），但豆包窗口只有一个，多个 ask 的界面动作仍排队 |
| 云电脑产物取回慢 | 靠「对话搬运」：列目录约 30 秒，文件按每段 6.8KB 逐段追问，越大越慢；默认单文件 200KB 上限；沙箱回收后旧文件取不到（`not_found`） |
| 响应慢 | 每个请求至少 10 秒，复杂任务数分钟 |
| 界面会动 | 调用时能看到输入框被填入、消息发送，这是真实的 UI 操作 |
| 依赖中文界面 | 元素选择器基于当前界面结构，豆包大改版可能需要更新 |

## 故障排查

| 症状 | 处理 |
|---|---|
| `CDP 端口 9222 不可用` | 快捷方式参数被重置，或客户端是更新后自启动的。检查快捷方式属性里的「参数」 |
| 加了参数仍无 CDP | 客户端已在运行，新进程把参数传给旧实例后退出。**先全部退出再启动** |
| `未找到 doubao-chat 页面` | 客户端主界面没加载完，等几秒或手动点一下界面 |
| `找不到输入框` | 停在登录页或加载中，检查 `doubao_status` 的 `logged_in` |
| 返回内容只有 `免费 / 今天 xx:xx` | 提取逻辑取到了元信息节点，属异常，重试一次 |
| 等待超时 | 任务太重，加大 `timeout` |
| 返回 `status=blocked` | 界面上有模态弹窗挡着，看 `dialog.text`，去客户端点掉再 `doubao_wait` |
| 返回 `status=awaiting_choice` | 豆包在反问，用 `doubao_choose` 选一个 |
| `doubao_status` 的 `missing_required` 非空 | 客户端可能改版或页面没加载完，看 `warnings` 和 `health.selectors` |
| 报错里带 `screenshot` | 打开这张图看出错瞬间界面卡在哪 |
| 回复串到上一个问题 | 并发了，改成串行 |

## 实现说明

```
server.py        MCP 服务端（手写 JSON-RPC over stdio，无第三方依赖）
cdp_client.py    CDP 客户端（连接、发消息、读回复）
cloud_fetch.py   云电脑产物取回的纯函数（分块规划 / base64 抠取 / 输出解析）
tests/           协议冒烟 + 选取/清洗用例
mcp.local.json   MCP 注册配置（install.py 生成）
```

发消息的三个关键步骤：

1. `Input.insertText` 塞入文本
2. **手动派发 `InputEvent`** —— 少了这步 React 状态不更新，回车无效
3. `Input.dispatchKeyEvent` 发送回车

读取回复：`[data-testid*="message"]` 不止命中消息气泡，还会命中 `message-list`
（整个会话容器）和 `message_action_bar`。现在锚定单条正文
`[data-testid="message_text_content"]`，并**以本轮提问气泡为锚点**：只取 DOM 顺序在提问之后的节点；
找不到提问就报错，不返回旧回答。
