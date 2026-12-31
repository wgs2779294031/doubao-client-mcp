# 调用豆包工具 · doubao-client-mcp

[![PyPI](https://img.shields.io/pypi/v/doubao-client-mcp)](https://pypi.org/project/doubao-client-mcp/)
[![CI](https://github.com/wgs2779294031/doubao-client-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/wgs2779294031/doubao-client-mcp/actions/workflows/ci.yml)

在 Windows 上通过 MCP 或命令行调用已登录的豆包桌面客户端。可发起对话和工作任务、比较模型、检索历史、收取文件和生成的图片视频。v2 提供 **独立后台桌面**，日常使用豆包时仍可保留自己的主窗口。

Unofficial MCP server for the Doubao desktop client on Windows. It operates a real client through its local debugging port. Use a dedicated Windows desktop to keep automation out of your working window.

## 先选运行方式

| 你想做什么 | 设置 | 实际效果 |
| --- | --- | --- |
| 调用时启动，用完自动退出 | `--managed-background` | 专用后台桌面，默认空闲 30 分钟后检查退出。适用于单次命令和 MCP 服务 |
| 一边用电脑，一边让智能体调用豆包 | `DOUBAO_DESKTOP=background` | 使用 Windows 独立桌面、专用用户目录和独立端口。首次需要手动登录一次 |
| 观察专用客户端里的操作 | `DOUBAO_ISOLATED=1` | 独立用户目录，窗口仍在当前桌面，默认端口 9333 |
| 沿用以前的主窗口 | 不设上面两个选项 | 默认连接 9222。切换对话、打开菜单等操作会反映在你自己的豆包上 |
| 先取回任务号，晚点收答案 | 在提问时传 `background: true` | 确认发送后返回。可与上面任一方式组合，单独使用仍会操作已选的窗口 |

后台桌面在启动前就与当前输入桌面分开。工具核对客户端程序、端口、进程创建时间、用户目录和窗口所属桌面，重连时还要匹配原页面。无法确认就停止，不会自动切到主窗口。没有安装常驻服务、定时任务或全局键鼠钩子。

独立桌面只隔离窗口。同一账号仍可能同步聊天记录。豆包工作模式的本地代理、外部应用和系统通知可能在正常桌面出现。只需问答时优先用 `mode: "chat"`，支持云电脑的任务可以选择 `env: "cloud"`。让客户端操作本机软件之前请核对任务和授权。

## 接入后台桌面

需要 Windows 桌面登录会话、已安装的豆包桌面客户端和 Python 3.8 以上。建议用 Python 3.12。以下命令在 PowerShell 中运行。

```powershell
python -m pip install -U doubao-client-mcp
python -m doubao_client_mcp --version
python -m doubao_client_mcp --login
```

首次运行 `--login` 会打开专用豆包窗口。请在客户端里完成登录，停留在空白聊天页。确认登录后，工具会请求这个专用窗口正常退出，再在后台桌面启动同一配置。不会读取验证码、复制主窗口的登录数据或强制结束进程。等待期间按 Ctrl+C 可中止，稍后用相同配置重新执行。遇到未保存提示，请先自行处理。

```powershell
$env:DOUBAO_DESKTOP = "background"
python -m doubao_client_mcp --call doubao_status
```

确认输出的 `desktop_verified` 和 `usable` 都为 `true`。登录完成后，日常启动和退出用下面两条命令。两条命令按需单独执行。

```powershell
python -m doubao_client_mcp --ensure-background
python -m doubao_client_mcp --stop-background
```

- `--ensure-background` 复用现有专用实例，若未启动则按需拉起。端口就绪后，普通后台最多再等 60 秒，托管后台最多再等 120 秒，确认同一个进程已登录、能够输入且桌面归属正确，返回 `status: "ready"` 和 `usable: true`。MCP 后台配置可调用 `doubao_launch` 并传 `{"wait_ready":60}`。托管模式冷启动时省略该参数默认最多等 120 秒，其他情况默认只等端口。显式传 0 始终只等端口。
- 遇到 `login_required` 请在本机手动登录，`blocked` 表示有弹窗或选项待处理，`not_ready` 时先检查状态。不要因为就绪超时而切换到主窗口或重复启动。
- 后台默认使用 9444。自定义端口时，在首次登录前设置 `$env:DOUBAO_CDP_PORT = "9555"`，并在 MCP 配置中使用相同值。不同端口对应不同用户目录。
- `--login` 与 `--stop-background` 仅供本机命令行使用。退出会检查未收取的任务、草稿、附件和弹窗，并核验进程已退出。普通主实例不在管理范围内。
- 多个实例共用客户端安装目录。豆包自身的更新程序可能退出其他窗口。启动前会检查已知的待更新标记，发现风险且其他豆包仍在运行时停止新启动。若提示更新，先保存工作，正常退出其他实例。更新结束后先用 `doubao_status` 核验。新版更新机制可能变化，检查无法覆盖所有更新情形。
- 专用实例需要重新登录时可用 `--login`。若同端口已有其他前台独立实例，先在该实例正常退出。锁屏、权限受限、启动器改版或页面未加载完都可能导致核验失败。

### 按需启动与空闲退出

首次登录后，给每次单独的命令加上 `--managed-background`，或在 MCP 服务器的 `args` 中设置它。该选项已包含独立后台桌面。以下示例先读取模型菜单，再做一次诊断。第二条命令不会刷新空闲计时。

```powershell
doubao-client-mcp --managed-background --call doubao_models
doubao-client-mcp --managed-background --call doubao_doctor
```

- 需要窗口的请求会按需启动专用实例，一旦界面就绪就执行原操作。队列按剩余时间缩短等待。超时返回 `not_ready` 时保留原实例，尚未派发本次请求，请先复查状态。已有窗口时复用。仅列出工具、查询本地回执、`doubao_status` 或 `doubao_doctor` 不会启动客户端。首次登录和重新登录仍需本人执行 `--login`。
- 完成窗口操作后，单次命令或 MCP 服务可以退出。隐藏计时进程继续观察同一个专用客户端，客户端结束时它也结束。只启动 MCP 服务或只查状态不会创建计时器。无需安装系统服务、定时任务或开机项。
- 默认空闲 1800 秒。可用 `--managed-background --idle-seconds 900` 改成 15 分钟。同一端口的各个调用方应使用相同的状态目录和时长。最近一次托管窗口操作的时长设置生效，检查间隔最长 30 秒，正常退出还需要少量时间。
- 工具会等待正在操作窗口的调用，保护队列与多步任务的处理间隙。还有未收取或送达不明的任务、正在生成、草稿、附件、弹窗、更新风险或归属不明时保留现场。排除阻塞后会复查。若已发出退出请求但未确认成功，新的有效操作前不会重试。不会强制结束、确认弹窗或切换到主窗口。
- 本机状态目录下的 `background/managed-<端口>.json` 记录最近一次计时状态变化。例如 `tracking` 表示计时，`in_use` 或 `busy` 表示暂缓，`stopped` 表示正常退出已确认。此记录可能滞后。若宿主会清理全部子进程，计时器也可能随之结束，下一次托管窗口操作会重新检查。

### 查看后台是否在运行

想知道「还要多久才退出」「哪些任务还没收取」时，在同一个端口和数据目录执行以下命令。它只读 Windows 专用后台，不启动或关闭客户端，不重置计时，不写调用统计，也不打开主窗口。

```powershell
doubao-client-mcp --managed-background --call doubao_background_status
```

| 返回字段 | 如何判断 |
| --- | --- |
| `status`、`desktop_verified`、`logged_in`、`usable` | `ready` 表示已确认该后台可用。`login_required` 需要本人登录，`loading` 先等加载，`disconnected` 表示已核对进程但未能确认调试连接。`changed` 或 `unverified` 应先核对归属。未知布尔值为 `null` |
| `profile_processes` | 未监听时才检查专用配置。`no_listener` 表示仍有客户端进程，`residual_helpers` 表示只检测到辅助进程，通常可稍后复查。`process_check_failed` 表示无法确认。不要据此强制结束进程 |
| `timer.remaining_seconds` | 按最后一次有效窗口操作和实际生效的 `timeout_seconds` 计算。倒计时到 0 表示达到检查条件，仍需复查任务和界面。当前命令传入的 `configured_seconds` 不会修改已有计时 |
| `timer.state` | `tracking` 计时中，`due` 已到检查时间，`inactive` 无计时，`detaching` 计时器仍在收尾。`unmanaged` 没有托管策略，`unbound` 没有匹配的策略，`watcher_missing` 计时进程缺失，`invalid_activity` 活动记录无效，`unknown` 无法核对。`attempted` 表示退出已尝试，先核对进程 |
| `blockers`、`timer.last_blocker` | 前者列出当前可确认的任务占用、弹窗等情况。后者是本轮空闲期间上次退出检查记录的原因，例如草稿、附件、正在生成或升级风险。条件可能已变化，空列表也不能作为退出许可 |
| `tasks` | `known` 为真时，`uncollected` 为非终态回执及去重后的待恢复记录总数。`running`、`waiting`、`uncertain`、`pending_turns` 分别表示回执仍在运行、等待选择或处理、送达待核对、独立恢复记录。回执可能落后于页面。`tasks.queues.queued` 是尚未绑定回执的队列项数，单独统计 |

默认各列出至多 10 条任务和队列明细。传入 `{"limit":0,"probe":false}` 可只看计数和进程计时，跳过页面和残留进程检查。此时 `offline` 仅表示未监听。详细结果不含问题、回答或页面文字，但任务号仍应留在本机。`tasks.known` 为假时不要把未读到的任务当作零。工具不会帮你收取回复或选择选项。

### MCP 配置

把下面的服务器条目合并到 MCP 宿主的配置，重新加载宿主。若宿主找不到命令，使用 `Get-Command doubao-client-mcp` 显示的完整路径。

```json
{
  "mcpServers": {
    "doubao-client": {
      "command": "doubao-client-mcp",
      "args": ["--background-desktop"],
      "env": {
        "DOUBAO_DESKTOP": "background",
        "DOUBAO_ISOLATED": "1",
        "DOUBAO_CDP_PORT": "9444"
      }
    }
  }
}
```

需要自动管理时，将示例里的 `args` 改为 `["--managed-background"]`。源码用户可运行 `python install.py --print-config --managed-background --idle-seconds 1800` 输出配置。普通后台使用 `--background-desktop`。加上 `--installed` 则使用已安装的命令。只打印配置时不会安装依赖、写文件或连接豆包。运行 `python install.py --managed-background` 会检查依赖和客户端，首次生成 `mcp.local.json`，已有文件会保留，需要自行合并配置。

### 试一次对话

用 UTF-8 参数文件可以避开 Windows 命令行引号和管道编码差异。首次执行会在豆包中创建测试会话，可能使用账号额度。

```powershell
$env:DOUBAO_DESKTOP = "background"
@'
{"question":"请给一个适合春游的活动建议。","mode":"chat","background":true,"request_id":"spring-01"}
'@ | Set-Content -Encoding utf8 .\ask.json
$job = python -m doubao_client_mcp --call doubao_ask --args-file .\ask.json | ConvertFrom-Json
$job
```

拿到 `task_id` 后可以在另一个进程取结果。PowerShell 5.1 若控制台中文乱码，先设置 `[Console]::OutputEncoding = [Text.UTF8Encoding]::new()`。

```powershell
@{task_id=$job.task_id; timeout=90} | ConvertTo-Json | Set-Content -Encoding utf8 .\wait.json
python -m doubao_client_mcp --call doubao_wait --args-file .\wait.json
```

`--args` 接收 JSON 对象，`--args -` 从标准输入读取 UTF-8 JSON。执行 `--list-tools` 查看完整参数和取值。省略命令行选项时启动 MCP stdio 服务。

## 智能调度

`doubao_smart` 在本地根据问题和显式参数推荐执行方式。默认 `action` 为 `preview`。预览不访问客户端、不读取附件、不写回执或用量。下面的例子只显示计划。

```powershell
doubao-client-mcp --managed-background --call doubao_smart --args '{"question":"请两个模型分别评估这个方案"}'
```

在 `plan` 中查看 `intent`、`tool`、`strategy`、`estimated_calls`、`reason` 和 `issues`。`runnable` 只说明参数和预算是否满足条件。实际模型、开关、技能和登录状态要在执行时确认。分类使用本地中英文规则，可能误判。如果要求没有被识别，请明确给出 `intent`，复杂任务可以分步执行。

| 要做的事 | `intent` | 执行方式 |
| --- | --- | --- |
| 翻译、简答、推理或写代码 | `chat`、`reasoning`、`code` | 普通对话，按当前菜单标签选择模型。`model` 使用完整名称，不能和 `strategy` 同传 |
| 分析附件 | `files` | 用 `files` 明确列出已获授权的文件绝对路径。执行时会上传文件，工具不会从问题中提取路径 |
| 查找公开资料 | `web` | 一次联网问答。默认要求可核验的联网开关，`network: "prompt"` 只在提问中请求联网 |
| 分头检索并比较来源 | `research` | 默认两次检索，再用一次普通对话汇总。没有指定模型名单时，两次检索可能使用同一个模型 |
| 多模型独立评审 | `panel` | 普通对话默认检查“快速”和“专家”。用 `models` 指定其他名单。`synthesize: false` 可取消汇总 |
| 执行云端工作 | `cloud` | 使用新的云电脑工作会话，不自动取回文件。要指定下载路径请用 `doubao_cloud_run` |
| 创作图片或视频 | `image`、`video` | 一次普通对话，选对应生成技能。批量下载与归档请用 `doubao_assets` |

### 确认计划后执行

将以下内容保存为 UTF-8 文件 `task.json`，运行 `doubao-client-mcp --managed-background --call doubao_smart --args-file task.json`。示例显式使用云电脑工作模式，需先确认操作权限，并按工作模式下 `doubao_models` 的当前名单替换模型全名。两次独立回答和一次普通对话汇总均可能消耗额度。

```json
{
  "action": "run",
  "request_id": "review-001",
  "question": "请两个模型分别评估把月报改为周报的利弊",
  "mode": "work",
  "env": "cloud",
  "models": ["豆包 2.1 Lite", "DeepSeek V4.1 Flash"],
  "max_calls": 3,
  "timeout": 600
}
```

- `run` 需要非空 `request_id`。默认每个方案最多 1 次提问。`max_calls` 包括汇总，超过预算整项不发。它不计金额、令牌、生成次数或客户端内部操作。`timeout` 是本轮调度秒数，包含排队。已经开始的操作可能稍后返回。
- 默认新建普通对话，云电脑任务使用工作模式。显式指定 `mode: "work"` 可能执行操作，`env` 可选择 `cloud` 或 `local`，省略时沿用当前工作环境。图片和视频技能使用普通对话。
- 部分版本的“专家”带有“即将升级到工作模式”提示。这类入口会被过滤，不会自动切换工作模式。智能评审在第一次提问前核对同一模式的名单。若普通对话缺少第二个模型，可明确选择工作模式并给出可用的 `models`。汇总始终在普通对话进行。
- 菜单有名称不代表账号有使用权限。模型弹出订阅提示时，本次选模停止，已发出的其他任务仍保留回执。工作环境的“本地运行”和“云端运行”分别对应 `local` 和 `cloud`。发送前会再次核对指定的环境。
- 自动选择推理、编程、附件或联网策略时，如果普通对话只剩“快速”，`plan.allow_fast_fallback` 会标明允许改用快速回答。实际使用时查看 `warning`、`results[0].model` 和 `results[0].routing.resolved_strategy`。手动指定意图、模型或策略时不会做这种替换。
- 自动判断时用 `allow` 列出可选操作，例如 `["web"]` 允许选择联网及多路联网调研，另可选 `cloud`、`image`、`video`。显式指定 `intent` 并执行即选择该操作。`allow` 只约束本工具的选择，不能禁用客户端已有的联网能力或限制豆包对问题的理解。
- 多模型加联网会推荐多路调研。无法合并的操作、缺少必要附件或授权、模型数量不符时查看 `plan.issues`。汇总会把问题和各回答节选再次发送给豆包。请自行核验外部来源。
- 查看 `results` 内的任务号和结果，汇总在 `synthesis`。重新执行时使用原请求号和相同任务参数，可调整等待时间。不同意图共用 `smart/<请求号>` 队列，改换问题、模型或执行流程会被拒绝。时间用尽时沿用原请求续跑。遇 `send_unknown` 先核对原会话，避免重发。忘记队列会解除防重复保护。

## 任务如何恢复

发送前记录会话和已有消息，发送后只接受能关联到本次提问的回答。相同实例、相同请求号和相同任务参数会返回已有任务，更换问题时需要新请求号。没有请求号的重复调用可能产生新消息。

| 收到的状态 | 下一步 |
| --- | --- |
| `done` | 读取 `answer`、`answer_id`、`artifacts`、`sources` 和 `media`。工作任务可能只有文件 |
| `running` | 保留 `task_id` 或 `conversation_id`，用 `doubao_wait` 继续等。确认发送后不需要再提问 |
| `dispatching` 或 `send_unknown` | 先核对原会话。有任务号时用 `doubao_task` 的 `recover` 并指定原会话 ID。无法确认时不会自动补发 |
| `awaiting_choice` | 给用户展示选项。用原任务号和 `panel_id` 调 `doubao_choose`，多选用 `choices` |
| `blocked` | 检查客户端对话框或授权提示，处理后再继续。若发送尚未确认，用 `doubao_task` 的 `recover` 指定原会话核对。工具不会代替用户确认 |
| `submitted` 或 `partial` | 逐项检查 `results` 和 `remaining`。提交成功只表示派发完成 |
| `failed`、`error` 或 `cancelled` | 先看 `error`、`hint` 与原会话，再决定是否另建任务 |

同一端口串行操作界面，多个会话可以同时在豆包里生成。任务不会由额外的常驻进程轮询。MCP 的取消通知中断本次等待，已发送的消息仍在豆包里。需要停止生成时使用 `doubao_task` 的 `cancel`，并核对 `stopped`。

## 顺序执行一组任务

`doubao_queue` 可以按顺序逐项发送、收取答案，任何时候都能用同一个 `request_id` 接着跑。下面两项默认各开一个新对话。

```json
{
  "request_id": "trip-test-01",
  "tasks": [
    {"question": "列出外出写生要带的三件物品。", "mode": "chat", "strategy": "fast"},
    {"question": "想出两个适合速写的街景。", "mode": "chat"}
  ],
  "timeout": 180
}
```

把 JSON 存成 `tasks.json`，运行 `doubao-client-mcp --background-desktop --call doubao_queue --args-file tasks.json`。队列中每项沿用 `doubao_ask` 的业务参数，统一使用外层请求号和时间预算。预算到期时已开始的客户端操作可能稍后返回。服务不在两次调用之间自行派发。

| 操作 | 用法 |
| --- | --- |
| `stage` | 登记编号和任务摘要，暂不发消息 |
| `run`（默认） | 顺序发送并收取，重试使用同一请求号和原列表。已完成项直接返回缓存 |
| `list`、`get` | 列出本机队列，或按 `request_id` 读取该队列的回执。两者均不连接豆包 |
| `forget` | 只清除队列映射和保存的参数。保留子任务和豆包会话。再次提交相同请求号会新建队列 |

遇到 `inputs_required` 请带上原任务列表。默认只记摘要和回执。需要重启后只凭编号接着发时，显式传 `save_inputs: true`，Windows 会用当前用户的 DPAPI 加密暂存参数。全部任务结束并收齐或清除队列时删除库中的密文。请保护本地目录和外部备份。附件只保存路径，派发时读取文件，期间请勿替换文件。回答、会话标识和任务回执仍按原有规则保存在本机。

队列遇到待选项、弹窗或送达不明时暂停。先按上表处理子任务，再续跑。仅在你希望跳过已明确失败或已取消的任务时传 `continue_on_error: true`。不要提前删除子任务回执。单项可用 `doubao_resume` 加 `task_id` 自动续收。已完成的从本机取，已确认发送的可以在独立后台按需恢复，读取异常最多额外复查一次。它不会补发原问题。

## 模型选择和空闲退出

- 用 `doubao_route` 查看当前菜单下的建议模型及理由。只读菜单，不发问题。普通对话可能只提供“快速”和“专家”，工作任务菜单可能列出具体模型。发送时在 `doubao_ask` 或队列项里传 `strategy`，可选 `auto`、`fast`、`reasoning`、`code`、`research`、`balanced`。这些是基于本地文字和菜单标签的建议，不能保证模型能力、价格或联网。设置 `preferred` 可限定有序模型全名列表，无法唯一匹配时停止。显式 `model` 与策略互斥。不设置时保持原有选模方式。
- 希望单次命令结束后继续计时，使用[托管后台](#按需启动与空闲退出)。原有的 `--background-desktop --idle-seconds 1800` 仅在 stdio 服务存活期间检查。只检查一次可用 `--release-if-idle 1800`。不启用上述选项时，普通后台本身不会创建计时器。

## 让豆包分头处理，再收回结果

下面四个工具都需要稳定的 `request_id`。把示例保存为 UTF-8 的 `args.json`，将命令中的工具名替换为对应名称。

```powershell
doubao-client-mcp --background-desktop --call doubao_panel --args-file args.json
```

### 让两个模型独立回答

`doubao_panel` 为每个模型开一个新会话，按顺序收齐回答，再开一个普通对话汇总。先用 `doubao_models` 核对当前模式的完整名称。下例仅适用于普通对话仍提供这两个独立模型的客户端，共发三次提问。

```json
{
  "request_id": "plan-review-01",
  "question": "一周内如何验证用户愿不愿意用共享工具柜？给出最小实验和失败条件。",
  "models": ["快速", "专家"],
  "synthesis_model": "快速"
}
```

普通对话是默认模式。要选工作模式中的具体模型，指定 `mode: "work"` 和对应的模型全名，按需指定 `env: "cloud"`。工作模式可能执行操作，先确认任务和权限。`synthesis_model` 始终取普通对话的模型名。`synthesize: false` 可以省去汇总，不要再传 `synthesis_model`。

### 查资料和比对来源

`doubao_research` 分别要求查找一手资料和反例。默认调用两次，沿用客户端选模，不能保证背后是不同模型。也可以像上例一样传 `models`。`web_search: true` 要求客户端有能核对的联网开关，省略时只在问题中要求检索。

```json
{
  "request_id": "moon-sources-01",
  "question": "请查找两家天文机构对月球的公开介绍，并列出原文链接。"
}
```

两个工具都返回 `results`、`evidence` 和可选的 `synthesis`。汇总会向豆包再次发送问题、每份有效回答最多 3,000 字的节选和部分来源标题。不要提交不能再次分享的内容。程序区分引用卡、检索参考和正文链接，去除重复回答和重复网址。`shared_sources` 表示多份回答提及同一网址，`unique_sources` 表示只在一份回答中出现。网址不同也可能同源。研究流程中，带可比较网址的不同回答少于两份会返回 `insufficient_sources`。`fact_checked` 始终为 `false`，重要结论请打开原文核对。

### 批量生成和归档

`doubao_assets` 按顺序调用图片或视频生成技能，可能逐项消耗额度。每项仅收取对应类型，默认每项合计上限 32 MiB。`continue_on_error: true` 可跳过明确失败的任务，遇到送达不明或待选项仍暂停。

```json
{
  "request_id": "shapes-01",
  "dest": "D:/Doubao/exports",
  "items": [
    {"kind": "image", "prompt": "白色背景上的蓝色木块，正方形图片"},
    {"kind": "video", "prompt": "白色背景上三枚蓝色木块依次倒下，原创无声短片"}
  ]
}
```

客户端可能在视频提示后追加当前时长和分辨率。请以实际输出为准，尤其要检查音轨。只有排队通知时继续等待。若豆包只回复文字，`needs_review` 表示需要读原回复，可能是参数待确认、拒绝或其他说明。工具不会替你确认。

需要补充信息时，先取得对应授权，再用 `doubao_ask`，带上该项的 `conversation_id` 和新的稳定请求号回答。等后续任务完成后，向原批次的参数中添加 `"follow_ups": [{"index": 2, "task_id": "后续任务号"}]`。序号从 1 开始，只接收同一会话内后续已完成的任务。此操作只收取文件，保留原始 `results`。下次复查该批次也带上这组 `follow_ups`。

### 在云电脑生成并取回文件

`doubao_cloud_run` 只在新的云电脑工作会话派发任务。`files` 是要上传的本机附件。要取回文件，请同时提供 `paths` 和本机 `dest`，至多 8 个文件，默认每个上限 200,000 字节。相对路径从本次云工作目录开始。只需要文字结果时，省略这两个字段。

```json
{
  "request_id": "cloud-table-01",
  "question": "在当前云工作目录将 1 到 5 和对应平方写入 squares.csv。",
  "paths": ["squares.csv"],
  "dest": "D:/Doubao/exports"
}
```

每个文件都会在原会话追加元数据查询和必要的分段请求。中断后先带原参数重查。若返回 `check_download`，请核对目标会话和本地目录，确认需要继续再把 `retry_id` 传入 `retry_download`。每次重试编号只对该次未完成的取回有效。不要让程序循环申请重试。

### 续跑与校验

- 每次调用的 `timeout` 默认 600 秒。已经开始的操作可能稍后才返回。按 `status`、`next_stage` 和每项回执判断进度。超时后用同一工具、请求号和原业务参数续跑，不能把 `ok` 单独当成完成标志。
- 用 `doubao_queue` 的 `get` 和返回的 `queue_request_id` 可查看派发记录。流程不额外保存待发问题。遗忘主队列会连带清除汇总队列和下载进度，保留任务回执和文件。再用原请求号会重新派发。
- `doubao_assets` 和 `doubao_cloud_run` 要求 `dest` 为本机绝对目录。产物按 `类型/队列号/四位序号` 分开存放，`manifest.json` 记录文件名、大小和 SHA-256。`downloads` 逐项列出结果，`artifacts` 列出文件。重试时会核对已有清单和文件，发生变动时保留现场。请先核实来源和内容再打开文件。

## 34 个工具

| 用途 | 工具 |
| --- | --- |
| 启动和诊断 | `doubao_launch`、`doubao_status`、`doubao_doctor`、`doubao_background_status` |
| 多模型、调研与批量交付 | `doubao_panel`、`doubao_research`、`doubao_assets`、`doubao_cloud_run` |
| 对话、附件、续等与回答选项 | `doubao_ask`、`doubao_ask_file`、`doubao_wait`、`doubao_choose` |
| 查看任务和调度 | `doubao_smart`、`doubao_task`、`doubao_tasks`、`doubao_batch`、`doubao_collect`、`doubao_compare`、`doubao_queue`、`doubao_resume` |
| 必要时切换页面读取模型、工作台和技能 | `doubao_models`、`doubao_route`、`doubao_library`、`doubao_capabilities` |
| 当前会话、侧栏、消息和历史 | `doubao_conversation`、`doubao_conversations`、`doubao_messages`、`doubao_search`、`doubao_export` |
| 来源与媒体 | `doubao_sources`、`doubao_media` |
| 云电脑文件 | `doubao_cloud_get`、`doubao_cloud_cache_clear` |
| 本机统计 | `doubao_usage` |

### 实用组合

- **已有会话**　传入 `conversation_id` 继续原上下文。新会话默认 `work`。选择模型、项目、环境、权限前先核对，只有新建会话能调整部分设置。`restore` 在结束后尝试返回原页，无法阻止中途切页。
- **工作台和模型**　先查 `doubao_capabilities` 和 `doubao_models`，再传 `workbench`、`skill`、`reasoning` 或 `model`。同题对照用 `doubao_compare`，每个模型会各发一条。用 `doubao_collect` 按任务号顺序收取。
- **联网与来源**　`web_search` 是要求设置客户端开关。若没有可核验的开关，明确传入会停止发送。省略时可在问题中要求检索。返回的 `source_status` 区分引用卡片 `citations`、检索参考资料 `references`、普通链接 `links_only`、无可见来源 `none_visible` 和无法读取 `unavailable`。逐条检查 `kind`，搜索时参考过的网页不一定支持回答中的具体结论。
- **折叠的参考资料**　用 `doubao_sources` 指定一条回答。默认尝试展开该回答的内置检索资料面板，读取后尝试恢复原状。设 `expand: false` 可只读当前可见内容。后台桌面收取回答时也会尝试展开。返回的 `reference_panel` 记录界面标注的资料数、读到的可见项数、本次展开的面板数和恢复结果，分别对应 `reported`、`visible`、`opened` 和 `restored`。资料链接经过过滤和去重，条数可能少于界面计数。
- **本地文件**　`files` 会把文件上传到对话。`doubao_ask_file` 把绝对路径写入工作任务，要求豆包在本机读取。限定必要文件和权限。产物列表只列出有本轮证据的文件，其他候选另列。
- **媒体**　用已完成的 `task_id`，或 `conversation_id` 与 `answer_id` 一起定位。单次下载用 `doubao_media`，`index` 从 1 开始，0 表示全部，默认合计上限 32 MiB。优先使用已渲染资源，部分视频需要预览后从豆包媒体域读取。缺少资源、链接过期或内容无法验证时查看 `failures`。
- **云电脑**　先用 `doubao_cloud_get` 列出目标会话目录，再传 `path` 或至多 8 项 `paths`。会向同一会话追加查询和分段请求，默认每个文件上限 200,000 字节。按长度和 SHA-256 校验后保存。重名保留旧文件，默认缓存已验证的分段，`cache: false` 可禁用。
- **历史**　`doubao_search` 优先传指定会话列表，省略时只检索侧栏可见的近期会话。导出使用 `doubao_export`，目标为绝对路径的 Markdown 或 JSON。已识别的纯媒体消息保留类型与消息号，不嵌入文件。下一次把 `next_message_id` 作为 `after_message_id`。扫描不完整或找不到起点时不写文件。

## 数据、权限与兼容性

- 调试端口能操作已登录的客户端。仅供可信的本机工具使用，请勿转发到局域网或公网。对话、上传、云电脑、模型和素材生成受账号及服务条款约束。
- 默认数据目录为 `%LOCALAPPDATA%\doubao-client-mcp`，可用 `DOUBAO_MCP_STATE_DIR` 指定。请选择长期保留的本地目录，避免临时目录、同步盘或按日期清理的缓存。登录、MCP 和命令行必须一致。迁移前确认无待办，再正常退出专用实例，保留原目录和回退方案，切勿复制运行中的个人资料。专用用户数据保存在 `profiles/<端口>`，独立模式和后台模式分别保存任务记录、云文件缓存与统计。不要共享整个目录。
- 本地任务记录可能包含回答、路径和文件信息。`doubao_task` 的 `get` 只读缓存，`refresh` 查询原会话，`forget` 清除本机任务及请求号，之后同一请求号可再次发送。云文件缓存用 `doubao_cloud_cache_clear` 清理。清理本地记录不会删除豆包中的会话。
- `doubao_usage` 汇总本机调用、返回状态与耗时，不能用于核算真实扣费。`DOUBAO_MCP_USAGE=0` 可关闭计数，`clear: true` 可清空统计。默认不截图。仅排障时启用 `DOUBAO_MCP_SCREENSHOTS=1`，截图可能包含私人内容。
- 分享问题请优先导出 `doubao_doctor` 的白名单报告。可用 `destination` 指定已有目录里的新 JSON 文件。`doubao_status` 的详细输出可能包含页面标题和弹窗内容。
- 保留 `python server.py`、`from cdp_client import DoubaoCDP` 和已有 stdio 服务。支持旧版初始化和按请求协商的 MCP 工具调用。v2 严格校验已声明的参数，未知字段、字符串布尔值、无效端口会被拒绝。
- 本项目非官方，与字节跳动无关联。界面改版、账号差异和客户端权限可能影响功能。支持 Windows 桌面客户端，其他平台仅运行离线测试。

[开发与验收](https://github.com/wgs2779294031/doubao-client-mcp/blob/main/CONTRIBUTING.md) · [智能体操作指引](https://github.com/wgs2779294031/doubao-client-mcp/blob/main/SKILL.md) · [变更记录](https://github.com/wgs2779294031/doubao-client-mcp/blob/main/CHANGELOG.md) · [MIT 许可](https://github.com/wgs2779294031/doubao-client-mcp/blob/main/LICENSE)
