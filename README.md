# 调用豆包工具 · doubao-client-mcp

**MCP server for the Doubao (豆包) desktop client on Windows.** An AI agent can call Doubao — ask a question, let it read local files, use its online search and image/video generation — by driving the real desktop app over CDP. Works with any MCP client.

> 把豆包桌面客户端封装成 MCP 工具，让任意智能体可以编程调用它——**包括让它读你本机的文件**。

> **状态（2026-11-29）**：可用、欢迎 PR。官方 CLI（`@bytedance/doubao-cli`）目前只对团队/企业
> 订阅开放，个人账号仍需要本项目这类方案。非官方项目，与字节跳动无关。

## Features

- `doubao_ask(question, mode?, model?, files?, env?, permission?, project?, conversation_id?)` — 把问题发给真实的桌面客户端，返回回复正文；
  **默认在工作模式（办公任务）里新建**，`mode="chat"` 才是普通对话；
  `model` 指定模型（前缀匹配）；`files` 把本地文件当附件发进对话；
  `env` / `permission` / `project` 决定这条任务跑在哪、有什么权限、归到哪个项目；
  传 `conversation_id` 就在指定会话里继续（类型跟随该会话）
- **产物回传**：工作模式跑完会把落盘文件（路径/大小/时间）一起返回，`artifact_dir` 给目录
- **进度通知**：`tools/call` 带上 `_meta.progressToken`，`doubao_ask` / `doubao_wait` / `doubao_choose`
  在等待期间每 2 秒推一条 `notifications/progress`（已等秒数 + 界面上的阶段文本）
- `doubao_wait(conversation_id?, timeout?)` — 一个任务还在跑时，接着等它收尾（不发新消息）
- `doubao_choose(choice)` — 它反问澄清、弹出选项面板时，选一个继续（支持多选和「第 3/4 题」问卷）
- `doubao_models()` — 列客户端模型菜单里的可选模型（实测 17 个，含价格倍率）
- `doubao_ask_file(question, path)` — 传本地路径，豆包自己去读文件或目录（实测 3–5 分钟）
- `doubao_cloud_get(conversation_id?, path?, dest?)` — 取回云电脑会话里的产物文件（base64 贴回正文、分块搬运、sha256 校验），`path` 留空则先列云端目录
- `doubao_conversations(limit, keyword?)` — 列出侧边栏会话（标题 + ID），拿 ID 去接续对话
- `doubao_conversation()` — 当前打开的是哪个会话
- `doubao_status()` / `doubao_launch()` — 健康检查与冷启动
- **零 SDK**：手写 JSON-RPC over stdio，任何支持 MCP 的客户端都能接
- **不逆向接口**：只走客户端自己的本地调试端口，在真实界面里输入和发送，不伪造请求、不碰账号体系
- **免费个人账号可用**：官方 `@bytedance/doubao-cli` 目前仅团队/企业订阅开放
- Windows 11 实测通过，MIT 许可

## 能力边界

截至 v1.1.0，这个项目覆盖两条链路：**往会话里发一句话把回复取回来**，以及**按 ID 切到某个既有会话再发**。下面是实测结论，写在这里是为了避免误用。

**已经做到**

- 向会话发送一条纯文本消息，等待并返回这一轮的回复正文
- **默认走工作模式（办公任务）**：新建会话时先切到「工作」，豆包带文档编辑器、工具链和本机文件权限跑任务；`mode="chat"` 可退回到普通对话
- **指定会话继续聊**：传 `conversation_id`，先切过去再发，原会话上下文保留；返回值带回 `conversation_id`
- **执行环境 / 权限 / 项目可指定**：`env`（本地电脑 / 云电脑 / 设备名）、`permission`（始终询问 / 按需确认 / 全部允许）、`project`（归到哪个项目下），都只在新建时生效，落完会回读胶囊文本校验
- **枚举侧边栏会话**：标题 + ID，可按关键词过滤（只读，不动界面）
- `doubao_ask_file` 把本地路径写进问题，由豆包自己去读（文件或目录；能否解析取决于豆包自身能力）
- 查询状态：CDP 端口、登录态、输入框是否就绪
- 带调试端口启动客户端

**还没做到**

| 能力 | 现状 |
|---|---|
| 指定某一条对话 | ✅ 按 ID 切换（侧边栏可见的会话实测 1.3 秒；不在侧边栏的走 `Page.navigate` 兜底，未逐一验证） |
| 列出 / 读取历史 | ✅ `doubao_messages` 导出「谁说的 + 正文」，虚拟列表滚动扫，老消息正文从页面数据里取回；只覆盖侧边栏已加载的会话 |
| 新建会话 | ✅ 默认新建工作模式（办公任务），`mode="chat"` 新建普通对话；每次调用都会新开一个 |
| 上传附件 | ✅ `files` 参数，走隐藏的 file input 直接赋值，实测 md/pdf/图片能挂上并被读到内容 |
| 切模型 | ✅ `model` 参数，按前缀匹配菜单项；选不中直接报错。**按会话生效**，不动你其他会话 |
| 深度思考 / 推理强度 | 🟡 同一菜单里的「推理强度 最高/高」是会话设置，暂未做参数 |
| 执行环境 | ✅ `env`：本地电脑 / 云电脑 / 设备名。云电脑**已真切**：胶囊 1.7 秒切过去，任务真在云端跑（`pwd` 实测返回 `/home/user/Doubao/chats/<会话ID>`）；云端产物用 `doubao_cloud_get` 取回（先列目录、再分块 base64 搬运、sha256 校验） |
| 文件与联网权限 | ✅ `permission`：始终询问 / 按需确认 / 全部允许，实测切换并回读校验 |
| 项目归属 | ✅ `project`：按名字前缀匹配侧边栏项目 |
| 联网开关 | ❌ 完全跟随客户端当前设置 |
| 流式输出 / 中途取消 | 🟡 仍是一次性返回；取消会先试着点停止按钮、再退回发 Esc，停在哪儿以界面为准，拿不到已生成的部分 |
| 富内容 | 🟡 回复文本照旧只给文字；但**工作模式落盘的产物会带回路径**（`artifacts` / `artifact_dir`） |
| 并发 | 🟡 界面操作串行（一个窗口，点击/输入必须排队），但**任务可以重叠**：A 会话还在跑时切到 B 派活没问题，A 在服务端继续跑，之后切回来用 `doubao_wait` 收结果（实测见「多会话并行」一节） |
| 并发 | 🟡 界面操作串行（一个窗口，点击/输入必须排队），但**任务可以重叠**：A 会话还在跑时切到 B 派活没问题，A 在服务端继续跑，之后切回来用 `doubao_wait` 收结果（实测见「多会话并行」一节） |
| 界面自检 | ✅ `doubao_status` 的 `health` 给出关键节点命中数、缺哪些必需项、现在有没有弹窗或选项面板挡着；`warnings` 直接说人话 |
| 出错截图 | ✅ 报错时自动抓一张现场图，返回里带 `screenshot` 路径（默认系统临时目录 `doubao-mcp-shots/`，可用 `DOUBAO_MCP_SHOT_DIR` 改） |
| 断线恢复 | ✅ 只读调用遇到 CDP 连接断了会自动重连重试一次；`Input.*` 不重放（免得打两遍字），直接报错 |
| 弹窗阻断 | ✅ 等待中弹出模态弹窗（`role=alertdialog` / `role=dialog`）会提前返回 `status=blocked`，带弹窗文案和按钮；没人点掉就不会干等到超时 |
| 跨平台 | ❌ 仅 Windows 验证过 |

## 这个项目做什么

豆包桌面客户端能联网检索、读写文件、生成图片视频、操作浏览器和桌面软件。
但这些能力只有你手动点界面时才可用。

本项目通过 CDP（Chrome DevTools Protocol）控制客户端，把它封装成 MCP 工具：

```python
doubao_ask(question)                              # 默认新建工作模式任务
doubao_ask(question, mode="chat")                 # 普通对话
doubao_ask(question, conversation_id="384...")    # 指定会话继续聊
doubao_conversations(limit=20)                    # 列侧边栏会话，拿 ID
doubao_conversation()                             # 现在在哪个会话
doubao_ask_file(question, path)                   # 传本地路径，豆包自己去读
doubao_status()                                   # 检查可用性
doubao_launch()                                   # 启动客户端
```

外部智能体只要支持 MCP，就能调豆包干活。

## 与官方 CLI 的对照（2026-11-29）

官方 CLI（`@bytedance/doubao-cli`，Beta）已具备的能力：

| 能力 | 官方 CLI | 本项目 |
|---|---|---|
| 本地文件读写 | ✅ | ✅（已实测读桌面目录） |
| 子 Agent 并行 | ✅ OrganizerAgent | ❌ |
| 定时任务 | ✅ cron scheduler | ❌ |
| AGENTS.md 项目约定 | ✅ | ❌ |
| 会话恢复 /resume | ✅ | ❌ |
| 权限策略 /permissions | ✅ | ❌ |
| 稳定性 | 高（官方维护） | 中（依赖界面结构） |
| 单次延迟 | 秒级 | 10 秒起，复杂任务数分钟 |
| **账号门槛** | **仅团队/企业订阅** | **免费账号即可** |

个人免费账号目前只能靠社区方案（本项目是其中之一）；团队/企业订阅用户建议直接用官方 CLI。

## 快速开始

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 一键安装 + 自检
python install.py
```

`install.py` 会检查依赖、找豆包客户端、生成 `mcp.local.json`、验证 CDP 连接。

**如果第 5 步提示 CDP 未开启**，需要让豆包带调试端口启动：

- **推荐**：右键桌面豆包图标 → 属性 → 「目标」框末尾加一个空格和
  `--remote-debugging-port=9222`
- **或**手动启动：`"...\Doubao.exe" --remote-debugging-port=9222`

> 不需要 `--remote-allow-origins=*`：连接时显式 `suppress_origin=True`，握手不带 `Origin` 头，
> 而 Chromium 只校验带该头的连接。实测豆包内核 147 会拒绝 `http://127.0.0.1:9222`
> 这个自身 origin（403），但放行不带 Origin 的连接。去掉参数后，浏览器里的网页
> 无法反过来驱动你的客户端（见「安全边界」）。

⚠️ **如果豆包已在运行，必须先完全退出再启动**（Chromium 单实例限制）。

## 接入 MCP

`install.py` 生成的 `mcp.local.json`：

```json
{
  "mcpServers": {
    "doubao-client": {
      "type": "stdio",
      "command": "<你的 python 路径>",
      "args": ["<本项目路径>/server.py"],
      "cwd": "<本项目路径>"
    }
  }
}
```

合并到你所用智能体的 MCP 配置里即可。

⚠️ **单次请求的超时仍要放宽**：`doubao_ask` 常见 10–30 秒，`doubao_ask_file` 实测 3–5 分钟。
多数 MCP 客户端默认 60 秒请求超时，不改配置会先判失败——把单次超时设到 600 秒以上，或改用命令行模式。

和 v1.1.0 的区别：服务端不再是一条线程从头堵到尾。`tools/call` 在线程池里跑，
`tools/list`、握手、取消通知这些协议动作在长任务运行期间照常响应；真正需要串行的是
**豆包窗口本身**，多个 `ask` 的界面动作会排队，排到了再操作。
任务本身可以在服务端重叠——A 还在跑时切到 B 派活，A 不会被中断（见「多会话并行」）。

## 安全边界

- CDP 端口只绑 `127.0.0.1`，外网访问不到；但**本机任何程序连上都能读对话、发消息**。
- 启动参数**不要**加 `--remote-allow-origins=*`。本项目连接时 `suppress_origin=True`，
  握手不带 `Origin`；Chromium 的校验只作用于带 `Origin` 的连接。
- 实测（2026-11-29，豆包内核 147.0.7727.149）：带 `Origin: http://127.0.0.1:9222`
  会被 403 拒绝，不带则正常；加 `*` 等于让任意网页也能连。
- 用完后正常退出客户端即可关闭端口，不需要常驻。

## 命令行直接用

```bash
# 列工具
python server.py --list-tools

# 查状态
python server.py --call doubao_status --args "{}"

# 提问
python server.py --call doubao_ask --args "{\"question\":\"你好\"}"

# 在指定会话里提问（ID 从 doubao_conversations 拿）
python server.py --call doubao_ask \
  --args "{\"question\":\"接着上面说\",\"conversation_id\":\"384xxxxxxxxxxxxxx\"}"

# 列出侧边栏会话
python server.py --call doubao_conversations --args "{\"limit\":10}"

# 读本地目录
python server.py --call doubao_ask_file \
  --args "{\"question\":\"这目录里有什么\",\"path\":\"C:\\\\某个路径\"}"

# 带附件提问
python server.py --call doubao_ask \
  --args "{\"question\":\"这份文件里写了什么\",\"files\":[\"D:\\\\资料\\\\a.pdf\"]}"
```

## 为什么不直接调网页接口

官方没有开放个人版 API。直接复用网页端的 `/chat/completion` 会被平台风控拒绝
（错误码 `710022004`，`error_msg` 写的是 "rate limited"，实际是风控而不是限流）。

本项目不走这条路：它只用客户端自己的本地调试端口，在真实客户端里完成输入和发送，
不伪造请求、不碰账号体系。代价是慢、依赖界面结构，见「已知限制」。

## 为什么必须用客户端而非网页版

网页版跑在字节的**云电脑沙箱**里。给它一个本地路径，它会回答：

> 我没办法直接读取你电脑本地 ... 这个文件夹里的文件

只有客户端是本机进程，才有文件访问权。这是本项目相较网页方案不可替代的价值。

## 已知限制

| 项 | 说明 |
|---|---|
| 平台 | 仅 Windows 验证过 |
| 依赖客户端 | 豆包关了就不能用 |
| 必须开 CDP | 需带 `--remote-debugging-port` 启动 |
| 界面操作串行 | 只有一个窗口，点击/输入这类操作必须排队；并发派活时，第二个任务的「发送」动作要等前一个动作做完。任务本身可以在服务端重叠 |
| 单次请求慢 | 每请求至少 10 秒，读目录/分析图片实测 3–5 分钟，接入方需放宽单次超时 |
| 工具调用排队 | 协议层可并发，但豆包窗口只有一个，多个 ask 的界面动作仍然串行；真正的并行发生在任务已经在豆包那边跑起来之后 |
| 并发数未知 | 豆包账号侧允许多少任务同时跑没有测过，不建议一次开十几个会话压测 |
| 切走看不到进度 | 进度通知只属于正在等待的那次调用；切到别的会话后，原任务只能等它完成再切回来收 |
| 弹窗会中断等待 | 界面上出现模态弹窗（`role=alertdialog`/`dialog`，比如登录失效、确认框）时，`ask`/`wait` 会提前返回 `status=blocked` 并带上弹窗文案与按钮——需要人去客户端点掉，再 `doubao_wait` 接着等 |
| 取消不撤消息 | 取消时会试着点停止按钮、找不到就发 Esc，但按钮没有稳定标识，停不停得下来以界面为准 |
| 工作模式会反问 | 会弹选项面板要求先选。`ask` 返回 `status=awaiting_choice` + 选项列表（含单选/多选、第几题），用 `doubao_choose` 选，不会干等到超时 |
| 长任务超时 | 工作模式常见 3–6 分钟且聊天区可能一直没有正文。超时不再当作失败：返回 `status=running` + `progress` + `conversation_id`，可接 `doubao_wait` 继续等 |
| 富内容不回传 | 回复里的图片/卡片拿不到；只有工作模式落盘的文件能靠路径回传 |
| 云电脑产物靠「对话搬运」 | 云端文件不在本机，`artifacts` 是空的；用 `doubao_cloud_get` 让豆包在云端终端把文件 `base64` 贴回正文再落地（默认存 `~/Doubao/cloud/<会话ID>/`）。限制：默认单文件上限 200KB（`max_bytes`），越大越慢（每段 120 行 ≈6.8KB 一次追问）；只认文件，目录要自己列出来后逐个取；云端沙箱闲置会被回收（隔夜实测文件就没了），过期取不到回 `status=not_found` |
| 响应慢 | 每请求至少 10 秒，读目录/分析图片实测 3–5 分钟 |
| 界面会动 | 调用时能看到真实的 UI 操作；指定会话会把你正在看的窗口切走 |
| 版本敏感 | 元素选择器基于豆包 2.37.18 中文界面，大改版可能失效 |

## 技术要点

### 发消息必须三步

```python
# 1. 塞文本
Input.insertText(text)

# 2. 关键：手动派发 input 事件
#    少了这步，React 内部状态不更新，回车时它认为输入框是空的
el.dispatchEvent(new InputEvent('input', {bubbles: true, ...}))

# 3. 回车
Input.dispatchKeyEvent(key='Enter')
```

第 2 步是最容易踩的坑。

### 读回复要挑对节点

`[data-testid*="message"]` 会同时命中 **5 类**节点，其中两个是陷阱：

- `message-list`：整个会话容器，实测 5361 字、104 行。取"最长"会一次性返回整段对话
- `message_action_bar`：复制/点赞按钮条，只有 11 字
- `union_message` / `message-block-container` / `receive_message`：同一内容的 4 层嵌套，外层带"免费""今天 02:29"

正确做法：**锚定单条正文 `[data-testid="message_text_content"]`**，缺失时再退化到
`message_content`，最后才用模糊匹配；并以本轮提问气泡为锚点，只取 DOM 顺序在其之后的节点。
只靠"长度最长 + y 最大"会在页面滚动时抓到 `message-list`，把历史对话当成回复。

### 工作模式怎么进

客户端里「对话」和「工作」不是两个窗口，而是新建页 `/chat` 上的一个胶囊开关
（`conversation-mode-switch`），滑块 `translateX` 为 0 表示对话、一个按钮宽表示工作。
它只在新建页出现；一旦进入某个会话（`/chat/<id>`），类型就固定了，页面里没有这个开关。

所以自动化只有两条路：点侧边栏的「新工作任务」按钮进新建页，或在新建页里点胶囊切一下。
前者是 `div` + React 事件，`element.click()` 不触发，必须用 `Input.dispatchMouseEvent`
发真实的 `mousePressed` / `mouseReleased`。

进了工作模式，页面会多出文档编辑器（`flow_doc_editor`）和右侧产物面板，
全页 `contenteditable` 元素能到几百个——输入框不能再靠「取第一个 contenteditable」，
要锚定 `[data-testid="chat_input_input"]`。

### 多会话并行：能重叠，但不能同时点

一个很自然的疑问：能不能让 Codex/Claude 开几个豆包会话当「子智能体」？
能，但要分清「任务并行」和「操作并行」。

实测（2026-12-05）：

1. 会话 A 派一篇 2000 字散文，`timeout` 压到 35 秒，返回 `status=running` + 会话 ID；
2. 立刻新开会话 B 问一句短的，26.8 秒就答完——此时 A 还在跑；
3. 再切回 A，`doubao_wait` 6 秒收齐全文 2058 字。

结论：**任务在豆包服务端并行执行，切页面不会打断**；但**界面动作仍然串行**——
只有一个窗口，第二个任务的聚焦、输入、回车必须等前一个动作做完。
所以外部编排器能「派活 → 去别处派活 → 回来收」，却不能让两个任务同时打字。

四个容易踩的点：

- 进度通知只属于正在等待的那次调用，切走之后原任务只能等完成再切回来收；
- 任务中途弹选项面板会一直挂着，没人答就停在那儿，要定期扫 `awaiting_choice`；
- 所有子会话共用同一账号、同一客户端、同一套默认权限和环境；
- `artifacts` 只覆盖那次 `ask` 的时间窗，切换会话后要重新收。

### 故障自检与恢复（v1.14.0）

客户端改版最怕「坏了但看不出哪儿坏了」。这版把能探测的都摆到明面上：

- `doubao_status` 新增 `health` 与 `warnings`：
  - `health.selectors`：7 个关键节点的命中数（`input_box` / `contenteditable` /
    `send_button` / `mode_chip` / `model_chip` / `conversation_item` / `message_text`）；
  - `health.missing_required`：必需节点（`input_box` 或 `contenteditable`）缺失时列出来，
    此时 `usable=false`，不会让调用方白跑一趟；
  - `health.dialog` / `health.options_panel`：现在有没有弹窗、选项面板挡着。
  - `send_button` 只在输入框有字等状态下才出现，按可选项处理，缺了不报警。
- 出错自动截图：工具报 CDP 错误时顺手 `Page.captureScreenshot` 存一张现场图，
  返回字段 `screenshot` 是绝对路径。默认落 `%TEMP%\doubao-mcp-shots\doubao-时间戳.png`，
  可用环境变量 `DOUBAO_MCP_SHOT_DIR` 改目录。
- 断线自动重连：`_call` 遇到连接断开类异常（WebSocket 已关闭、连接重置、BrokenPipe），
  且方法是只读的（`Runtime.evaluate` / `Page.captureScreenshot` / `Page.navigate`）时，
  重新找 `doubao-chat` 目标、重连并重试一次；「等超时」不算断线，不重连；
  `Input.insertText` / `dispatchKeyEvent` / `dispatchMouseEvent` 不重放——
  发到一半断了宁可报错，也不能把字打两遍。
- 弹窗不再干等：等待循环每轮顺带查可见的 `[role=alertdialog]`、`[role=dialog]`，
  发现就抛 `BlockedDialog`，服务端回 `status=blocked` + `dialog: {text, buttons}` + 会话 ID；
  `doubao_wait` 也补上了选项面板识别（以前只有 `ask` 会），反问时回
  `status=awaiting_choice` + `choices`，不再拖到超时。
- 踩过的小坑：判断弹窗可见不能用 `offsetParent !== null`——`position:fixed` 的弹窗
  `offsetParent` 恒为 null，会漏判；改用 `getBoundingClientRect()` 宽高 +
  computedStyle 的 display/visibility/opacity。
- 真机验证：往页面里注入一个临时 `role=alertdialog`（fixed 定位）→ `blocking_dialog()`
  正确读出文案和按钮；注入后调 `ask`，11.3 秒抛 `BlockedDialog`；撤掉弹窗后
  `wait_for_answer` 收齐 206 字正文，接着再问一句「只回复两个字：正常」20 秒返回「正常」。
  新增 `tests/test_resilience.py`（23 条，不需客户端）。

### 云电脑产物取回（v1.15.0）

云电脑会话的沙箱在云端，本机看不到它的文件系统，`artifacts` 永远为空。
v1.15.0 起新增 `doubao_cloud_get`：在**同一个云会话**里追问云端终端，让它把文件
`base64` 贴回聊天正文，再从回复里抠出来、拼接、解码、`sha256` 校验、落盘
（默认 `~/Doubao/cloud/<会话ID>/<文件名>`）。

- 列目录：`path` 留空（或 `/` 结尾）→ 追问 `find '<dir>' -type f -printf '%s %p\n'`，解析出大小+路径
- 取文件：先 `wc -c '<p>'; sha256sum '<p>'` 拿 `size` 和 `sha256`，再按 **120 行一段**
  （`base64 '<p>' | sed -n 'a,bp'`，每段 9120 字符）逐段要；每段最多试 2 次；
  拼接后先比长度、再比 sha256，都对上才返回 `verified: true`
- 路径：绝对路径，或相对云电脑工作目录 `/home/user/Doubao/chats/<会话ID>`（`~/` 展开为 `/home/user/`）

实测踩出来的四个坑：

1. **不能用普通的 `ask()` 等取回回复**：它的完成判据看界面上的计时器/「正文多久没变」，
   云端消息头上残留着旧的「已处理 X 分 X 秒」，长 base64 贴到一半停几秒就被当成结束
   （实测一条回复只读到 95 字符就返回了）。所以新增 `DoubaoCDP.ask_until(question, check)`：
   **按「正文是否已经达到预期字符数」判完成**，15 秒正文不变且没达标才放弃。
2. **`base64 -w0`（挤成一行）不可用**：让模型贴 2 万字符的单行输出，它循环重复到
   18 万字符还停不下来（前 1.2 万字符倒是正确的）。只用默认 76 列换行的输出，模型能逐行照抄；
   抄多了也不怕——截前「本段应得字符数」个字符正好是正确内容。
3. **单条回复装不下 ~8 万字符**：5.98 万字节的文件 base64 后 79,736 字符（1,050 行），
   模型明确说「超过单条回复的输出上限」→ 必须分块（120 行一段，9 段）。
4. **云端沙箱闲置会被回收**：隔夜再追问 `/tmp/v116/*` 全部 `No such file or directory`。
   取不到时返回 `status: "not_found"`，`hint` 提醒先列目录、沙箱回收后旧文件也没了。

真机验证（2026-12-27 ~ 28，云会话全新建立）：

| 操作 | 结果 | 耗时 |
|---|---|---|
| 列工作目录 | 4 个文件（大小+路径） | 26–28 秒 |
| 取 `small.txt`（10B） | 校验通过，`hello-v116` | 15 秒 |
| 取 `bin.dat`（600B 二进制） | 校验通过 | 21 秒 |
| 取 `huge.txt`（59,800B → 9 段，相对路径） | 校验通过，`verified: true`，字节/ sha256 一致 | 949 秒（约 16 分钟） |
| 取不存在的文件 | `status: not_found` + 云端原话 | 11–20 秒 |

新增 `tests/test_cloud_fetch.py`（64 条，纯函数，不需客户端）：分块规划、base64 抠取/截断、
整轮往返（分块 → 重复内容 → 截取 → 拼接 → 解码 → sha256 一致）、`wc -c`+`sha256sum` 解析、
`find` 列表解析、路径规整、提示词。

### 窗口最小化（后台）还能用吗

能，实测（2026-12-27）：

1. 窗口可见 → Win32 `ShowWindow(SW_MINIMIZE)` 最小化（`IsIconic=True`，
   `document.visibilityState=hidden`）；
2. 调 `doubao_ask` 问「只回复两个字：后台」，25.5 秒返回「后台」；
3. 整个过程中窗口保持最小化、没有被弹出来；`SW_RESTORE` 后窗口宽度/高度原样（987×732）。

顺带发现：带独立 `--user-data-dir` + `--remote-debugging-port=9333` 可以起第二个豆包实例
（多出一个「豆包」窗口，9333 的 CDP 可用，主实例 9222 不受影响）；
但独立配置是全新未登录状态，需要重新扫码，而且本工具端口目前写死默认 9222。

### 反问澄清：选项面板长什么样

需求不够具体时，工作模式会弹一张卡片：一行问题 + 若干带标题和说明的选项。
DOM 上是 `fieldset[class*="interaction-options"]` 包着一排 `label`，
每个 label 里嵌一个 `input`——`radio` 是单选，`checkbox` 是多选。

关键差别：

- **单选**点一下就立刻发出去，没有「确定」按钮；判成功的标志不是面板消失，
  而是**面板换了内容**（多轮澄清时下一题会立刻顶上来）。
- **多选**勾完还得点「下一个」；问卷会显示「3 / 4」这种进度，最后一题之后才提交。
- 选完的答案会作为一条用户消息回传，之后照常等回复。

内部方法 `choices()` 负责读这张卡片（问题、选项、单选/多选、第几题），
`pick_choice()` 负责点，对外的工具是 `doubao_choose`。

### 三个胶囊：环境、权限、项目

新建页的输入框左下方有三个胶囊，都是「点开 → 菜单里挑一项」：

- `chat_input_action_mode`（文案「本地电脑」）：菜单是
  「对话 / 工作任务 本地电脑 / 工作任务 云电脑 / 某个设备名」，所以要按**包含**匹配，
  整串相等会一个都点不中。
- 权限胶囊（文案就是当前档位，可能是「始终询问 / 按需确认 / 全部允许」）：
  没有固定 testid，只能按这三个文案去找那个 button；切完文案会变，所以定位时要接受三种值。
- 「项目」胶囊：菜单项是 `[role="option"]`（不是 menuitem），最后两项是
  「创建新项目」「通过本地文件夹创建项目」，要排除，否则前缀匹配会误点。

三个都不是 DOM 事件能打动的，得 `Input.dispatchMouseEvent` 发真鼠标。
切完都回读胶囊文本校验，对不上直接报错——避免"点了但没生效"被当成成功。

### 附件：绕开系统对话框
输入区藏了两个 `input[type=file]`，其中 `[data-testid="upload-file-input"]` 带 `multiple`，
accept 覆盖 pdf/txt/docx/xlsx/pptx/md/图片/音频/代码。不用模拟点击（那会弹系统选择框、抢焦点），
直接走 DOM 域三步：

```
DOM.getDocument        -> 拿根 nodeId
DOM.querySelector      -> 拿 file input 的 nodeId
DOM.setFileInputFiles  -> 把路径数组塞进去，change 事件自己会触发
```

两个坑：`_call()` 返回的是完整信封 `{"id":..., "result":{...}}`，取 `root.nodeId`
要先剥一层 `result`；判断是否挂上不能数附件元素个数（同一张卡片有重复节点），
要等输入区文本里出现文件名。

### 产物：从 DOM 的绝对路径反推落盘位置

工作模式产出文件时，右侧面板元素的属性里带**绝对路径**
（`data-file-name="C:/Users/.../new-chat-1/xxx.md"`）。所以收集产物是两条腿：
先扫这些属性，再兜底递归扫 `~/Doubao/chats/<今天>/`。只认白名单后缀、必须真实存在、
mtime 晚于本次任务开始时间（留 120 秒容差），否则会把面板上残留的旧产物算成本次结果。

## 文件结构

```
.
├─ doubao_client_mcp/     Python 包（pip 安装的就是它）
│  ├─ server.py           MCP 服务端（手写 JSON-RPC over stdio）
│  ├─ cdp_client.py       CDP 客户端
│  └─ cloud_fetch.py      云电脑产物取回的纯函数（分块规划 / base64 抠取 / 输出解析）
├─ server.py              兼容入口（旧 mcp 配置里的路径仍可用）
├─ cdp_client.py          兼容入口
├─ pyproject.toml         打包配置（PyPI: doubao-client-mcp）
├─ install.py             一键安装 + 自检
├─ audit.py               发布前脱敏审计（通用模式，不含个人信息）
├─ audit.words.local.txt  本机自定义敏感词（不入库，.gitignore 已排除）
├─ audit_selftest.py      审计模式自检（样本全为假值）
├─ mcp.local.json         MCP 配置（install.py 自动生成，不入库）
├─ requirements.txt
├─ CONTRIBUTING.md        贡献指南
├─ SKILL.md               给 AI 读的说明书
├─ llms.txt               项目摘要（llms.txt 约定，供模型抓取）
├─ LICENSE
├─ .github/workflows/     CI（协议测试 + 脱敏自检）
└─ tests/
   ├─ test_mcp_stdio.py   协议冒烟测试（有断言，可进 CI）
   ├─ test_cloud.py       云电脑工作目录拼接用例
   ├─ test_cloud_fetch.py 云电脑产物取回的纯函数用例（64 条）
   ├─ test_resilience.py  健康自检 / 弹窗识别 / 截图回落（23 条）
   ├─ test_extract.py     回复文本清洗用例
   ├─ test_select.py      回复节点选取用例
   └─ test_e2e.py         端到端测试（需 DOUBAO_E2E=1 才真发消息）
```

## 验证记录

2026-11-29，Windows 11 + 豆包客户端 2.37.18（Chromium 147）：

- 快捷方式透传 `--remote-debugging-port` 正常，双击后 4 秒 CDP 可用
- 无 `--remote-allow-origins` 参数下握手成功（`suppress_origin=True`）
- MCP 握手、工具列表、`doubao_ask`、`doubao_ask_file` 均实测通过
- 新建会话里发一条消息并取回真实回执（"收到"）

2026-12-03，同一环境：

- 会话 URL 确认是 `doubao://doubao-chat/chat/<id>`，侧边栏 36 个 `/chat/<id>` 锚点
- `doubao_conversation` / `doubao_conversations` 实测返回当前会话与 8 条历史（标题正确）
- `open_conversation` 实测：切走 1.4 秒、切回 1.3 秒，均通过侧边栏点击路径完成
- `doubao_ask(conversation_id=...)` 端到端实测：在指定会话里问"只回复两个字：收到"，
  正确返回"收到"，且 `conversation_id` 与请求一致（未串到其他会话）

## 变更记录

**2026-12-28 · v1.15.0 云电脑产物取回**

- 新增 `doubao_cloud_get(conversation_id?, path?, dest?, timeout?, max_bytes?)`：把云电脑（`env="cloud"`）
  会话的沙箱产物取回本地。`path` 留空先列云端目录（`find -printf '%s %p'`）；给文件路径则先
  `wc -c` + `sha256sum` 拿大小和校验和，再按 120 行一段追问 `base64 | sed -n 'a,bp'`，
  每段截前「应得字符数」→ 拼接 → 解码 → 长度 + sha256 双重校验 → 存
  `~/Doubao/cloud/<会话ID>/<文件名>`（`dest` 可改保存目录，`max_bytes` 默认 200000）。
- 新增 `DoubaoCDP.ask_until(question, check, ...)`：按「正文是否已达到预期」判完成，
  不看界面计时器——云电脑消息头残留的「已处理 X 分 X 秒」会把普通 `ask()` 的等待判据骗到提前返回。
- 新增模块 `doubao_client_mcp/cloud_fetch.py`（分块规划、base64 抠取/截断、`wc -c`+`sha256sum` 解析、
  `find` 列表解析、路径规整、提示词，全部纯函数）。
- 实测（云会话）：列目录 26–28 秒；取 10B 文本 15–17 秒、600B 二进制 21 秒；59,800B 大文件
  分 9 段约 16 分钟（949 秒）校验通过（bytes 一致 + sha256 一致）；不存在的文件回
  `status=not_found` + 云端原话（11–20 秒）。
  云端沙箱闲置会被回收：隔夜实测 `/tmp/v116/*` 全没了，取不到就回 not_found 并提示先列目录。
- 踩坑：`base64 -w0` 单行输出时模型会循环重复贴到十几万字符不可用；单条回复装不下 ~8 万字符；
  只认默认 76 列换行的 base64 + 分块。
- 新增 `tests/test_cloud_fetch.py`（64 条）；`tests/test_mcp_stdio.py` 工具清单加 `doubao_cloud_get`。
- 版本号 1.14.0 → 1.15.0。

**2026-12-27 · v1.14.0 故障自检与恢复**

- `doubao_status` 增加界面自检：`health.selectors` 给出 7 个关键节点的命中数，
  `missing_required` 列出缺失的必需节点（缺了 `usable=false`），
  `health.dialog` / `health.options_panel` 报告有没有东西挡路，`warnings` 用大白话汇总。
- 出错自动截图：`doubao_ask` / `wait` / `choose` / `messages` 等工具报 CDP 错误时，
  自动存一张现场图，返回里多一个 `screenshot` 绝对路径（默认系统临时目录
  `doubao-mcp-shots/`，环境变量 `DOUBAO_MCP_SHOT_DIR` 可改）。
- CDP 断线自动重连：只读方法（`Runtime.evaluate` / `Page.captureScreenshot` /
  `Page.navigate`）遇到连接断开，重找页面、重连、重试一次；`Input.*` 不重放；
  socket 等了太久（超时）不算断线。
- 弹窗探测：等待循环里检查可见的 `role=alertdialog` / `role=dialog`，有就抛
  `BlockedDialog`，`doubao_ask` / `wait` / `choose` / `ask_file` 统一回
  `status="blocked"` + `dialog:{text, buttons}`；`doubao_wait` 也补上选项面板识别
  （回 `status="awaiting_choice"` + `choices`），不再傻等到超时。
- 修复：可见性判断不能用 `offsetParent`——`position:fixed` 的弹窗 `offsetParent`
  恒为 null；改看 `getBoundingClientRect()` + computedStyle。
- 新增 `tests/test_resilience.py`（23 条）。真机端到端：注入假弹窗 → 11.3 秒
  抛 `BlockedDialog` → 撤掉后 `wait_for_answer` 收齐 206 字 → 再问一句 20 秒正常返回。
- 顺带实测「后台调用」：窗口最小化后照常可调用（25.5 秒拿到回复，窗口全程不弹出）；
  带独立 `--user-data-dir` 和 9333 端口可起第二个实例（全新未登录）。
- 版本号 1.13.1 → 1.14.0。

**2026-12-05 · v1.13.1 多会话到底能不能并行，测清楚了**

- 以前文档里写「单窗口串行、并发会串消息」，这句话只对了一半。实测：
  会话 A 派一篇 2000 字散文（`timeout` 压到 35 秒，返回 `running`），
  立刻新开 B 会话问一句短的，26.8 秒答完；此时 A 还在跑；
  再切回 A，`doubao_wait` 6 秒收齐全文 2058 字。
  也就是说**任务在服务端能重叠，切页面不会打断**，串行的只是界面动作。
- 能力边界表的「并发」从 ❌ 改成 🟡，已知限制拆成三条：界面操作串行、
  工具调用排队、并发数未知；补两条坑：切走看不到进度、选项面板会挂住等人答。
- 新增「多会话并行：能重叠，但不能同时点」一节，写了实测步骤和四个注意点，
  方便外部编排器（Codex/Claude）照着搭「多会话工位」。
- 纯文档改动，没动代码；版本号 1.13.0 → 1.13.1。

**2026-12-03 · v1.13.0 云电脑真切过了**

- `env="cloud"` 从 v1.6.0 起一直只验证到「菜单项存在」，这版真跑了两轮。
  实测：胶囊 1.7 秒从「本地电脑」翻成「云电脑」，没有额外等待；发任务后正常出结果
  （`pwd` 任务共用时 16 秒），全程没有卡在「启动中」。
- 摸清云端工作目录规律：`/home/user/Doubao/chats/<会话ID>`。
  对比本地是 `~\Doubao\chats\<日期>\new-chat[-N]`——云端那层**没有日期**，直接用会话 ID。
- 由此暴露一个坑并顺手补上：`artifacts` 是靠扫本机目录收集的，云电脑里没有本机文件，
  所以这个字段必然是空的（不是漏收）。现在云环境返回里多一个 `cloud_workdir`，
  `note` 也写明「云端产物在 xxx」，避免调用方以为任务什么都没产出。
- 边界照旧：云端文件本工具下载不回来，要取文件得在会话的终端/文件面板里操作。
  另外云端沙箱闲置会自动销毁，里面装的 CLI 工具会丢——这条是官方说明，不是实测。
- 新增 `tests/test_cloud.py`（目录拼接的 4 个用例）。
- 版本号 1.12.1 → 1.13.0。

**2026-12-03 · v1.12.1 补齐两处小口子**

- `doubao_choose` 也接进度通知了：它选完选项要接着等结果，同样可能等几分钟，
  现在跟 `doubao_ask` / `doubao_wait` 一样按 token 推进度。
- `doubao_status` 多返回一个 `server_version`：外部 agent 一上来就能确认
  对面跑的是哪一版，不用再靠猜。顺手也方便排「装了新版却连到旧进程」这类问题。
- 版本号 1.12.0 → 1.12.1。

**2026-12-03 · v1.12.0 长任务能报进度了**

- 支持 MCP 的 `notifications/progress`：客户端在 `tools/call` 的
  `params._meta.progressToken` 里给个 token，`doubao_ask` / `doubao_wait`
  在轮询里就会往 stdio 推进度（`progress` = 已等秒数，`total` = 该次 `timeout` 秒，
  同一请求内量纲一致）。
- 默认 2 秒一条（模块常量 `PROGRESS_MIN_INTERVAL`），既不会刷屏，
  也不至于让调用方等几十秒毫无反馈。没给 token 时一条都不发——不往 stdio 里灌无主通知。
- `doubao_ask` 进门先发一条「已收到，正在往豆包输入框里发」，
  之后每条带界面上读到的计时器/阶段文本，读不到就写「已等 N 秒」。
- 实现上加了个按线程保存的上报器（每个 `tools/call` 在自己的工作线程里，
  天然隔离），工具的轮询循环只管调 `on_progress(state)`，发不发、发多勤由上报器决定。
- 实测：真客户端问一句「只回复两个字：进度」，收到 4 条通知
  （progress 11/13/15/17，total 90，message「已等 N 秒，豆包仍在处理」），最后正文正常返回。
- 新增协议测试两条：带 token 时至少收到 2 条且 token 对得上、message 非空；
  不带 token 时通知条数不增加。
- 关于 MCP 原生 Tasks：2026-07-28 版已把它迁成官方扩展
  （`tasks/get` / `tasks/update` / `tasks/cancel` + `notifications/tasks`，
  结果带 `resultType:"task"`，`tasks/list` 被移除），实现成本高、客户端兼容性未知，
  这一版先不做，等真有客户端用了再说。
- 版本号 1.11.0 → 1.12.0。

**2026-12-03 · v1.11.0 工作台/技能/插件清单能读了**

- 新增 `doubao_library(kind, limit, keyword, restore)`：
  `kind=workbench` 读 22 个智能工作台，`skill` 读技能商店（实测 97 条），
  `plugin` 读插件（实测 66 条），`partner` 读工作伙伴。
  返回名字、分类、简介和「已使用 X 万次 / 安装 / 连接」这类元信息。
  `keyword` 在名字+简介+分类里做包含匹配，`restore=true`（默认）读完切回原页面。
- 这几个页都是懒加载 + 滚动加载，所以先滚回顶部再一屏屏往下扫，
  按卡片文本去重后统一排序（分类 → 名字，码位序）。
- 实测：workbench 22 条 / 5.9 秒、skill 97 条 / 17.3 秒、plugin 66 条 / 14.8 秒。
  `partner` 标签页当前账号下是空的，返回 0 条——不是解析失败，页面本身没内容。
- 顺手确认：`/chat/cron-jobs`（定时任务）页当前只渲染一个「新建」按钮，
  没有任何任务列表可读；客户端里看不到豆包自己那些定时任务。
- 新增单测 `tests/test_library.py`（排序、关键词命中简介/分类、limit 与 total、空结果）。
- 版本号 1.10.0 → 1.11.0。

**2026-12-03 · v1.10.0 历史正文能导出成文本了**

- 新增 `doubao_messages(conversation_id?, limit=30, max_chars=4000)`：
  把会话历史导成「谁说的 + 正文 + message_id」的数组，按时间顺序。
  `limit=0` 全量，`max_chars=0` 不截断。只读，不发消息，导完把滚动条放回底部。
- 两个坑都填了：
  1. 消息列表是虚拟列表（`v_list_scroller`），一屏只挂几屏 DOM，得滚动扫才拿得全；
  2. 更狠的是滚远之后客户端会把助手消息正文卸载，只剩几十像素的占位块，
     滚回来也不补渲染。这部分从页面里 React 的 props 取回原文
     （`props.children[0].props.children.props.message`，`message_id` 对得上，
     里面的 `tts_content` 就是全文），所以老消息也不会丢。
     DOM 有字就用 DOM，没有或更短就用页面数据——实测同一条消息 DOM 679 字、页面数据 1210 字。
- 实测本机 70 条消息的会话：全量导出 31 秒，70 条扫到、69 条有正文（1 条是无正文的过程块，
  已跳过），合计 39812 字，第一条到最后一条顺序正确；`limit=8` 只翻 2 屏、0.4 秒返回。
- 新增单测 `tests/test_history.py`（排序、丢空块、limit、截断、来源标记）。
- 版本号 1.9.0 → 1.10.0。

**2026-12-03 · v1.9.0 发送稳了，停止按钮找到真身了**

- 修掉新建页偶发发不出去：根因是焦点没落进真正的编辑器——外层
  `chat_input_input` 壳常常不可编辑，对它 `focus()` 没用，`insertText` 会静默丢掉。
  现在聚焦落到壳里面那个 ProseMirror 节点，塞完回读字数，空了自动重塞（最多 3 次）。
- 发送双保险：三连 Enter 后检查输入框残留，没发出去就真鼠标点可见的发送按钮兜底；
  每次发送前先清掉上一次的残留，不会把两次问题拼在一起。
  实测连续 3 轮新建页发送全部成功。
- `stop_generation` 重写。之前一直以为生成中的停止按钮没有 testid——
  其实有：`chat_input_local_break_button`，只是它是 div 不是 button，
  按 button 找永远扑空。现在顺序：精确 testid → 可点的「停止」类元素
  （只认 button / role=button / cursor-pointer，不盲点正文里带「停止」俩字的历史消息）
  → 位置兜底 → Esc，每步都返回真实的 `stopped` 布尔值和 `method`。
- 界面在「继续处理任务中」阶段可能**只有停止按钮、没有计时器**，
  `doubao_status` / `task_state` 现在把停止按钮可见也计入 working，
  不会把正在跑的任务误判成干完了。注意：任务开工前几十秒（工具执行阶段）
  界面上既没计时器也没停止按钮，这段窗口本来就无从停止。
- `doubao_ask` 新增 `restore` 参数（默认关）：开了就把窗口先记下来，
  任务跑完自动切回你原来的会话，测试不占你的屏。
- `doubao_choose` 支持整套问卷一次答完：传 `choices` 数组（每题一项，
  多选写 `"1,3"`），按顺序逐题点完；选项全对不上时把 `choice` 当「自定义描述」
  填进面板底部的输入框直接回。答案不够时停下，把剩下的题原样交回来，不瞎填。
- 版本号 1.8.0 → 1.9.0。

**2026-12-03 · v1.8.0 反问澄清能接住了**

- 新增 `doubao_choose(choice, timeout?)`：选项面板弹出来时选一个继续，选完自动等任务跑完。
- `doubao_ask` 轮询时一旦发现选项面板，立刻返回
  `status=awaiting_choice` + `question` + `choices`（含 `multi` 单选/多选标记、`step` 第几题），
  不再傻等到超时。
- 单选（radio）点 label 就直接发出，**没有确认按钮**；判成功的标志是「面板换了内容」，
  不是「面板消失」——多轮澄清时下一题会立刻顶上来，按消失判会误报失败。
- 多选（checkbox）是问卷形式（实测「3 / 4」），勾完要点「下一个」；
  `choice` 支持 `"1,3"` 这种多选写法。
- 实测整条链：模糊需求 → 第 1 题单选（投资/决策参考）→ 第 2 题单选（中国为主）
  → 第 3 题多选（1,2,3）→ 第 4 题单选（直接在对话里给正文）→ 拿到完整报告正文。
  中间每一轮都是 `awaiting_choice`，一路 `doubao_choose` 走完，没有一次超时。
- 版本号 1.7.0 → 1.8.0。

**2026-12-03 · v1.7.0 长任务不再「空等到超时」**

- 新增 `doubao_wait(conversation_id?, timeout?)`：一个任务还在跑时接着等，不发新消息，跑完返回正文和产物。
- `doubao_ask` 超时不再当失败：抛 `StillRunning`，服务端转成
  `{"ok": false, "status": "running", "progress": …, "artifacts": …, "conversation_id": …}`，
  调用方可以拿着 ID 接 `doubao_wait`，而不是两眼一抹黑。
- 工作模式完成判据改了：它跑长任务时**聊天区可以一个字都没有**，只在右边写文件。
  现在看界面上的「已处理 X 分 X 秒」计时器判断活没活（跑完就消失），
  配合「新产物出现」判定完成；只看正文会一直等到超时。
- 修掉产物串会话：兜底扫描会把**别的会话今天写的文件**算成本轮产出
  （实测一次返回了 new-chat-4、new-chat-7 的旧文件）。现在发送前对产物目录做一次快照，
  只有快照之后新增或被改过的文件才算这轮的。
- 实测：40 秒超时的短文任务，`ask` 直接拿到 `ai-glasses.md`（3137 字节，路径/大小都对）；
  另一次工作模式任务 1 秒超时 → 返回 `status=running` 和会话 ID → `doubao_wait` 6 秒后拿到正文。
- 版本号 1.6.0 → 1.7.0。

**2026-12-03 · v1.6.0 执行环境 / 权限档位 / 项目归属**

- `doubao_ask` 新增 `env`（local / cloud / 设备名）、`permission`（ask / auto / all）、
  `project`（按名字前缀匹配），只在新建时生效；传了 `conversation_id` 就忽略。
- 三者都是新建页输入框下方的胶囊，DOM 事件打不动，统一走 `Input.dispatchMouseEvent`；
  切完回读胶囊文本校验。
- 执行环境那项菜单实际是「对话 / 工作任务 本地电脑 / 工作任务 云电脑 / 设备名」，
  必须包含匹配；权限胶囊文案会跟着档位变（「全部允许」→「按需确认」），
  所以按三种文案一起找；项目菜单是 `[role="option"]`，末两项是创建入口，要排除。
- 实测：`permission=按需确认` 从「全部允许」切过去并回读成功；`project=知识问答` 归组成功；
  `env=local` 同值直接跳过。**`env=cloud` 没真切**（起云实例要几十秒），只验证了菜单项在。
- 版本号 1.5.0 → 1.6.0。

**2026-12-03 · v1.5.0 产物回传 / 停止生成 / 附件上传**

- **产物回传**：工作模式跑完，把本次新落盘的文件（绝对路径、大小、mtime）放进
  `artifacts`，同目录时再给一个 `artifact_dir`。来源两条：右侧面板元素的
  `data-file-name` 属性（本来就带绝对路径）+ 兜底递归扫 `~/Doubao/chats/<今天>/`。
  只认白名单后缀、必须真实存在、mtime 晚于任务开始（120 秒容差），避免把面板残留算进来。
  实测：让它写个 md，返回的路径/字节数/时间都对得上。
- **停止生成**：取消时先找可见的「停止/中断/终止」按钮点掉，找不到就发 Esc，
  返回 `{"stopped":…, "method":"click"|"escape"}`。实测**始终走 Esc 分支**——
  空闲态没有任何 stop/abort 类 testid，生成中的那个按钮也没有 testid 和 aria-label，
  靠选择器认不出来。所以这条只能算尽力而为，停没停以界面为准。
- **附件上传**：`doubao_ask` 新增 `files`，走隐藏的 `[data-testid="upload-file-input"]`
  直接 `DOM.setFileInputFiles`，不弹系统对话框、不抢焦点。判断挂没挂上不数元素个数
  （同张卡片有重复节点），等输入区文本出现文件名。
  实测：塞一个 md 进去问「口令是什么」，回「紫色犀牛 42」，内容确实被读到了。
- 版本号 1.4.0 → 1.5.0。

**2026-12-03 · v1.4.0 模型选择**

- `doubao_ask` 新增 `model`，按前缀匹配模型菜单项（「豆包 2.1 Pro」能命中
  「豆包 2.1 Pro 0.65x」）；选不中直接报错，不会静默退回别的模型。
- 新增 `doubao_models`：打开菜单读一遍选项再 Esc 关掉，返回标题和价格倍率标签。
  实测 18 项，其中「推理强度 最高」是设置项，已从模型列表里剔除。
- 模型选择是**按会话**的：在新建页换模型只改这一条，回到既有会话仍是原来的
  （实测新建页切到「豆包 2.1 Pro」后回到原会话，chip 仍显示「DeepSeek V4.1 Flash 最高」）。
- 菜单项是 `[role="menuitem"]`，innerText 形如「模型名 + 标签 + 价格」，
  所以匹配规则是「以模型名开头」，不是整串相等。
- 选完会回读 chip 文本校验，不一致就报错——避免"点了但没生效"却当成成功。

**2026-12-03 · v1.3.0 默认工作模式（办公任务）**

- `doubao_ask` 新增 `mode`（`work` / `chat`，默认 `work`）。新建会话时默认落在
  「工作模式」：带文档编辑器、右侧产物面板和本机文件权限，适合真的干活；
  `mode="chat"` 才退回普通对话。传了 `conversation_id` 时忽略 `mode`——会话类型是自带的。
- 模式切换没有快捷键也没有路由：新建页 `/chat` 的输入框上方有个胶囊
  （`conversation-mode-switch`），滑块用 `translateX` 表示选中项，0 是对话、一个按钮宽是工作。
  已存在的会话页没有这个胶囊，所以「模式」只对新建生效。
- 侧边栏 `create_office_task_button`（新工作任务）是 `div` + React 事件，
  `element.click()` 实测无反应，必须用 `Input.dispatchMouseEvent` 派发真实鼠标事件。
- 工作模式页面上有文档编辑器，全页 `contenteditable` 能到几百个；输入框选择器从
  「第一个 contenteditable」改为锚定 `[data-testid="chat_input_input"]`。
- 实测：`mode=work` 端到端跑通，新建一个工作模式任务，问「只回复两个字：办公」，
  返回「办公」。工作模式的会话 URL 与对话一致（`/chat/<id>`），回复节点也仍是
  `message_text_content`，所以发送/提取逻辑复用。

**2026-12-03 · v1.2.0 协议层：并发 + 取消 + 版本协商**

- **不再阻塞**：`tools/call` 丢进线程池，读循环立刻回去读下一行。以前一个 3 分钟的
  `doubao_ask` 会把 `tools/list`、`doubao_status` 和取消通知全部堵在管道里。
- **取消生效**：处理 `notifications/cancelled`，把请求 id 记进取消集合；工作线程排队时
  每 0.5 秒查一次，等待回复时每轮询一次，命中就抛 `CancelledError`，回 JSON-RPC `-32800`。
  代价写明：只停止等待，已经发出去的消息撤不回。
- **窗口级串行**：并发放在协议层，豆包窗口只有一个，所以真正操作界面的工具用一把锁排队，
  排队中也能被取消。
- **版本协商**：`initialize` 不再原样回显客户端的版本。客户端报的版本在支持表里就回同一版本，
  否则回本服务的最高版本。以前等于虚报能力，新客户端按新格式发请求会对不上。
- **ping**：2026-07-28 版规范已删除该方法，代码保留处理分支只为兼容旧客户端，并在注释里标了。
- **测试**：新增 `tests/test_protocol.py`，进程内起一个 `serve()`、用管道喂请求、
  注入一个可控的假慢工具，断言「慢工具跑着时 tools/list 仍秒回」「取消 2 秒内回 -32800」。
- 版本号 1.2.0；`SERVER_VERSION` 常量替代散落的字面量。

**2026-12-03 · v1.1.0 指定会话**

- 新增 `doubao_ask(conversation_id=...)`：先切到目标会话再发问，原会话上下文保留；
  返回值带回 `conversation_id` / `conversation_title`，下一轮传回去即可连续对话。
- 新增 `doubao_conversations`（列侧边栏会话，标题 + ID，可按关键词过滤）与
  `doubao_conversation`（查当前会话），均为只读，不切界面。
- 跳转实现三级降级：点侧边栏锚点（走 SPA 路由，实测 1.3 秒）→ `Page.navigate`
  到 `doubao://doubao-chat/chat/<id>` → 页内 `location.href`。每次都以
  `location.href` 校验 + 输入框就绪为成功判据，不靠"点了就当成功"。
- 会话 ID 从 URL 解析（`/chat/<id>`），并排除 `workbench` / `skills` / `cron-jobs`
  等非会话路由，避免把功能页当成会话。
- 已知取舍：切会话会把你正在看的窗口切走；调用期间若客户端正在生成回复，会被打断。

**2026-11-29 · 发布前修复**

- 脱敏：审计自检样本改为纯假值；个人项目名/用户名移入 `audit.words.local.txt`（不入库）；
  删除审计脚本里硬编码的密码片段；文档中的真实本机路径清除。`python audit.py` 已归零。
- 回复判定：放弃"打标记 + 基线快照"（实测切会话/重渲染会把旧节点重建，标记全丢）。
  改为**以本轮提问气泡为锚点**，只取 DOM 顺序在它之后的节点；找不到提问气泡直接报
  "消息可能没发出去"，不再返回旧回答。短回答（"收到"）也能正确取到。
- 选择器：实测 `[data-testid*="message"]` 会命中 `message-list`（整个会话容器，
  5361 字），页面滚动时"取最长"会把整段历史对话当回复。改为锚定
  `[data-testid="message_text_content"]`，并排除会话容器与按钮条。
- CDP 握手：`websocket-client` 会自动补 `Origin` 头，豆包内核 147 连自身 origin 都 403。
  改用 `suppress_origin=True` 后无需任何启动参数即可连接（实测通过）。
- CDP：`_call` 超时不再静默返回 `{}`，改为抛 `CDPError`，真实原因不再被吞。
- 安全：启动参数移除 `--remote-allow-origins=*`；连接改为 `suppress_origin=True`，
  实测无参数可连（详见「安全边界」）。
- 兼容：stdio 固定 UTF-8；`initialize` 回显客户端协议版本。
- 测试：冒烟测试加断言并返回退出码；端到端测试需显式开启。

## 参与贡献

欢迎 PR，尤其这几类：

- **适配新版客户端 DOM**——选择器失效是最常见的坏法，新版一发布通常就要修
- **把同步等待改成任务句柄 + 进度通知**（Tasks 扩展，见「已知限制」）
- macOS / Linux 客户端调研——目前只在 Windows 上验证过
- 文档、错误信息、测试用例

开发环境、测试命令和提交前检查见 [CONTRIBUTING.md](./CONTRIBUTING.md)。

## 免责

非官方项目，与字节跳动无关联。本项目只通过客户端自身的本地调试端口操作本机界面，
不修改客户端文件、不绕过账号体系，也不提供接口逆向或风控规避手段。

请自行确认使用方式符合软件许可与服务条款，不要用于批量滥用、代刷、绕过付费等场景。
作者不对使用后果负责。

## License

MIT © 2026 wgs2779294031
