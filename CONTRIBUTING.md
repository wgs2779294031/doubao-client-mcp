# 贡献指南

这个项目维护 Windows 豆包客户端的 MCP 和命令行入口。贡献选择器、错误处理或传输支持时，请带上能离线重现问题的样例。涉及账号、文件和界面的测试按需单独运行。

## 本地开发

使用 Python 3.12 可以覆盖离线、安装包和命令行测试。运行库最低支持 Python 3.8。依赖声明位于 `pyproject.toml` 与 `requirements.txt`。

```powershell
python -m pip install -r requirements.txt "setuptools>=68" wheel
python scripts/check_offline.py
python scripts/check_wheel.py
```

第一项检查逐个运行审计和离线脚本，隔离数据目录并阻止测试子进程连接本机或远程服务。第二项需要 Python 3.11 以上和支持 `--python` 的 pip，从干净源码副本构建 wheel，在临时虚拟环境中安装，再比较版本、stdio 握手和工具定义。GitHub Actions 在 Windows 与 Ubuntu 执行以上检查。

- 修改协议或参数时同步调整 `tests/test_mcp_stdio.py`、协议和 CLI 测试，确保中文、换行、代码缩进和空参数行为一致。
- 改动输入、模型、工作台或文件选择器时，使用合成页面覆盖按钮消失、菜单重排、延迟确认、资料未完全加载等情况。只读断线重试要验证原页面。对输入、点击和发送不能盲目重放。
- 改动任务时验证重试、取消、跨进程取回、旧会话和晚到回复。改变实例模式时应复核本地缓存不会串用。
- 改动独立桌面时验证当前输入桌面、程序、专用配置、端口和进程创建时间。不得在验证失败后回退到主窗口。退出只能请求受管实例正常结束，并等待进程确认。
- 增加云文件或媒体支持时，覆盖错误会话、内容变化、过大响应、重名、断点续传和校验失败。避免将临时下载地址写入诊断或公开日志。

## 可选测试

Windows 上可以单独运行一个不显示窗口的桌面归属测试。它只使用短时 Python 子进程。

```powershell
$env:DOUBAO_TEST_DESKTOP = "1"
python tests/test_desktop.py
Remove-Item Env:DOUBAO_TEST_DESKTOP
```

有 Playwright 和 Edge 的环境可以启用合成浏览器样例。脚本使用测试页面，不需要豆包账号。

```powershell
$env:DOUBAO_SYNTHETIC_BROWSER = "1"
python tests/test_capabilities.py
python tests/test_rich.py
Remove-Item Env:DOUBAO_SYNTHETIC_BROWSER
```

**真实客户端验收会创建两段测试会话，可能消耗额度。** 仅在账号所有者同意后运行。推荐先按 README 登录专用实例并确认状态。后台模式会发送一个临时中文文本附件。若使用主窗口模式，第二条会让本地工作任务读取一个临时文件，且会切换客户端界面。

```powershell
$env:DOUBAO_DESKTOP = "background"
$env:DOUBAO_E2E = "1"
python tests/test_e2e.py
Remove-Item Env:DOUBAO_E2E
```

检查 `desktop_verified`、`usable`、消息和产物归属。记录客户端版本、验证范围及未验证的条件。请勿把私人资料当作测试夹具。没有明确授权时不要发送额外消息、开通权限或生成付费素材。

## 反馈与发布

报告问题时附上复现命令、预期、实际状态和 `doubao_doctor` 输出。先检查内容，避免提交凭据、完整对话、调试端口列表、用户目录、缓存、截图或安装器生成的本机配置。可将需要排除的私人标识放进已忽略的 `audit.words.local.txt`，每行一个。

提交前执行 `git diff --check` 和上面的离线检查。PR 请注明验证范围及兼容性影响。贡献沿用 MIT 许可。

发布时同步更新包版本和项目版本，从相同的干净提交构建 sdist、wheel 并运行 `python -m twine check --strict`。在新的虚拟环境中用构建好的包复测，再发布对应的 GitHub 标签、Release 和 PyPI 版本。检查发布后的文件摘要、安装入口及工具清单。只上传当前版本的确切文件，避免上传旧构建物。
