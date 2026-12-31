# -*- coding: utf-8 -*-
"""
一键安装 / 自检脚本

做的事：
  1. 检查 Python 版本
  2. 检查并安装依赖（websocket-client>=1.8.0）
  3. 找豆包客户端
  4. 生成 mcp.local.json（路径按当前机器填）
  5. 检查 CDP 是否可用（客户端是否带调试端口启动）
  6. 打印下一步操作

用法：
    python install.py
    python install.py --print-config [--port 9333 --isolated] [--installed [命令路径]]
    python install.py --print-config --background-desktop [--port 9444]
    python install.py --print-config --managed-background [--idle-seconds 1800]
"""
import argparse
import os
import re
import shutil
import sys
import json
import subprocess

from doubao_client_mcp import config as settings

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET_MCP = os.path.join(HERE, "mcp.local.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEPENDENCY = "websocket-client>=1.8.0"


def step(n, text):
    print(f"\n[{n}] {text}")


def ok(text):
    print(f"    OK   {text}")


def warn(text):
    print(f"    注意 {text}")


def fail(text):
    print(f"    失败 {text}")


def check_python():
    step(1, "检查 Python")
    v = sys.version_info
    print(f"    {sys.version.split()[0]}  ({sys.executable})")
    if v < (3, 8):
        fail("需要 Python 3.8 或更高")
        return False
    ok("版本满足要求")
    return True


def _dependency_ready():
    from importlib import invalidate_caches, metadata
    invalidate_caches()
    try:
        version = metadata.version("websocket-client")
        match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.post\d+)?(?:\+[\w.-]+)?", version)
        if not match or tuple(map(int, match.groups("0"))) < (1, 8, 0):
            return False
        from websocket import (create_connection, WebSocketConnectionClosedException,
                               WebSocketTimeoutException)
        return all(callable(obj) for obj in (create_connection, WebSocketConnectionClosedException,
                                             WebSocketTimeoutException))
    except (ImportError, OSError, TypeError):
        return False


def check_deps():
    step(2, "检查依赖")
    if _dependency_ready():
        ok(f"{DEPENDENCY} 已安装且可导入")
        return True
    print(f"\n    正在安装: {DEPENDENCY}")
    r = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", DEPENDENCY],
        capture_output=True, text=True, errors="replace", creationflags=NO_WINDOW)
    if r.returncode == 0 and _dependency_ready():
        ok("安装完成且可导入")
        return True
    fail(f"安装或导入失败: {r.stderr[:300]}")
    print(f'    请检查同名模块冲突，或手动执行: python -m pip install "{DEPENDENCY}"')
    return False


def check_client():
    step(3, "查找豆包客户端")
    try:
        from doubao_client_mcp.cdp_client import _CANDIDATES
    except Exception as e:
        fail(f"导入 cdp_client 失败: {e}")
        return None

    for p in _CANDIDATES:
        if p and os.path.exists(p):
            ok(f"找到: {p}")
            return p

    fail("未找到豆包客户端")
    print("    已尝试以下位置:")
    for p in _CANDIDATES:
        print(f"      {p}")
    print("    请先安装豆包桌面客户端，或手动修改 doubao_client_mcp/cdp_client.py 里的 _CANDIDATES")
    return None


def build_config(path_python=None, port=None, isolated=False, installed=None, background_desktop=False,
                 managed_background=False, idle_seconds=None):
    """生成配置不依赖第三方包，也不启动任何外部命令。"""
    background = settings.background_desktop() or background_desktop or managed_background
    isolated = settings.requires_verification() or isolated or background
    if idle_seconds is not None and (not background or type(idle_seconds) is not int or idle_seconds <= 0):
        raise ValueError("--idle-seconds 仅用于独立后台，需要正整数秒数")
    if port is None:
        port = os.getenv("DOUBAO_CDP_PORT")
    if installed is not None:
        command = shutil.which(installed)
        if not command:
            raise ValueError("未找到已安装的 doubao-client-mcp，请检查 PATH 或显式提供入口路径")
        server = {"type": "stdio", "command": os.path.abspath(command), "args": []}
    else:
        server = {"type": "stdio", "command": path_python or sys.executable,
                  "args": [os.path.join(HERE, "server.py")], "cwd": HERE}
    if port is not None or isolated:
        port = settings.port_number(port if port is not None else (9444 if background else 9333))
        if isolated and port == 9222:
            raise ValueError("独立实例不可使用主端口 9222")
        server["env"] = {"DOUBAO_CDP_PORT": str(port), "DOUBAO_ISOLATED": "1" if isolated else "0"}
        if background:
            server["env"]["DOUBAO_DESKTOP"] = "background"
            server["args"].append("--managed-background" if managed_background else "--background-desktop")
            if idle_seconds is not None:
                server["args"].extend(["--idle-seconds", str(idle_seconds)])
    if os.getenv("DOUBAO_MCP_STATE_DIR"):
        state = os.path.abspath(os.path.expanduser(os.environ["DOUBAO_MCP_STATE_DIR"]))
        server.setdefault("env", {})["DOUBAO_MCP_STATE_DIR"] = state
    return {"mcpServers": {"doubao-client": server}}


def write_mcp(path_python=None, config=None):
    step(4, "生成 mcp.local.json")
    cfg = config or build_config(path_python)
    try:
        with open(TARGET_MCP, "x", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except FileExistsError:
        warn(f"已保留已有配置: {TARGET_MCP}，请核对 Python 和 server.py 路径")
        return False
    ok(f"已写入: {TARGET_MCP}")
    print(f"    内容:")
    print(json.dumps(cfg, ensure_ascii=False, indent=6))
    return True


def check_cdp(port=9222, isolated=False):
    step(5, "检查 CDP 连接")
    background = settings.background_desktop()
    isolated = settings.requires_verification() or isolated
    if isolated and (port == 9222 or (settings.requires_verification() and port != settings.port_number())):
        fail("独立实例配置与自检端口不符，未连接")
        return False
    try:
        from doubao_client_mcp.cdp_client import DoubaoCDP
    except Exception as e:
        fail(f"导入失败: {e}")
        return False

    if isolated:
        from doubao_client_mcp.instances import verify_instance
        try:
            verify_instance(port, isolated=True)
        except Exception:
            if background:
                fail(f"未确认后台桌面实例或端口 {port} 的归属，未连接")
            else:
                fail(f"未确认独立实例，请先用 doubao_launch 指定 isolated=true 和 port={port}")
            return False
    st = DoubaoCDP(port=port).status()
    if st.get("cdp_alive"):
        if st.get("port") != port:
            fail("客户端报告的端口与配置不符")
            return False
        ok(f"CDP 端口 {st['port']} 可用")
        health = st.get("health") or {}
        if health.get("missing_required") or health.get("error") or st.get("error"):
            warn("页面自检失败或关键节点缺失，请用 doubao_doctor 复查")
            return False
        if health.get("dialog") or health.get("options_panel") or st.get("loading"):
            warn("界面仍在加载或有待处理的弹窗或选项，请先用 doubao_status 检查")
            return False
        if st.get("has_input") and st.get("logged_in"):
            ok("界面就绪且已登录")
            return True
        warn(f"CDP 通了但界面未就绪: has_input={st.get('has_input')}, "
             f"logged_in={st.get('logged_in')}")
        print("    → 稍等几秒再试，或检查是否停在登录页")
        return False

    fail("CDP 端口不可用")
    if isolated:
        warn("请检查独立实例是否已启动，勿改动主实例快捷方式")
        return False
    print("\n    需要让豆包带调试端口启动。两种方式：")
    print("\n    方式 A（推荐）：改桌面快捷方式")
    print("      右键豆包图标 → 属性 → 「目标」框末尾加一个空格和：")
    print(f"      --remote-debugging-port={port}")
    print("      （不需要 --remote-allow-origins=*，连接已 suppress_origin，见 README）")
    print("\n    方式 B：命令行启动")
    from doubao_client_mcp.cdp_client import CLIENT_EXE
    print(f'      "{CLIENT_EXE}" --remote-debugging-port={port}')
    print("\n    注意：如果豆包已在运行，必须先完全退出再启动。")
    return False


def _check_isolated(port, background):
    """拒绝以登录桌面或其他端口替代指定的后台实例。"""
    if (not settings.requires_verification() or settings.background_desktop() != background
            or settings.port_number() != port):
        fail("子进程的桌面、隔离模式或端口与 MCP 配置不一致，未连接")
        return False
    return check_cdp(port, isolated=True)


def _check_config(cfg, created):
    """在实际生成的实例环境中检查。独立模式的每次 CDP 读取也会复核归属。"""
    env = cfg["mcpServers"]["doubao-client"].get("env", {})
    port = settings.port_number(env.get("DOUBAO_CDP_PORT"))
    if not created:
        try:
            with open(TARGET_MCP, encoding="utf-8-sig") as f:
                entry = json.load(f)["mcpServers"]["doubao-client"]
            args = entry.get("args", [])
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise ValueError
            if "--login" in args or "--stop-background" in args:
                raise ValueError
            existing = entry.get("env", {})
            # cli() forces background mode even if the environment says otherwise.
            if ({"--background-desktop", "--managed-background"}.intersection(args)
                    and env.get("DOUBAO_DESKTOP") != "background"):
                raise ValueError
            intended = cfg["mcpServers"]["doubao-client"]["args"]
            if ("--managed-background" in args) != ("--managed-background" in intended):
                raise ValueError
            def timers(argv):
                return [a.split("=", 1)[1] if "=" in a else argv[i + 1]
                        for i, a in enumerate(argv) if a == "--idle-seconds" or a.startswith("--idle-seconds=")]
            if timers(args) != timers(intended):
                raise ValueError
            keys = ("DOUBAO_CDP_PORT", "DOUBAO_ISOLATED", "DOUBAO_DESKTOP", "DOUBAO_MCP_STATE_DIR")
            if any(existing.get(key) != env.get(key) for key in keys):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            warn("已有配置无法确认或实例设置不一致，未连接。请用 --print-config 核对后再自检")
            return False
    if env.get("DOUBAO_ISOLATED") != "1":
        return check_cdp(port)
    # 直接调用会沿用安装进程的环境，可能漏检桌面或误用环境中的另一端口。
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import install; "
            "sys.exit(0 if install._check_isolated(int(sys.argv[2]), sys.argv[3]=='background') else 1)")
    desktop = env.get("DOUBAO_DESKTOP", "interactive")
    try:
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, HERE, str(port), desktop],
                                cwd=HERE, env={**os.environ, **env}, timeout=120,
                                creationflags=NO_WINDOW, capture_output=True,
                                encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        fail("无法完成独立实例自检，未尝试其他端口")
        return False
    print(result.stdout, end="")
    if result.returncode and not result.stdout:
        fail("独立实例自检未完成，未尝试其他端口")
    return result.returncode == 0


def _login_hint(env):
    def quote(value):
        return "'" + value.replace("'", "''") + "'"

    print("\n首次使用请在本机 PowerShell 设置与 MCP 一致的环境，再登录专用实例：")
    for key in ("DOUBAO_DESKTOP", "DOUBAO_ISOLATED", "DOUBAO_CDP_PORT", "DOUBAO_MCP_STATE_DIR"):
        if key in env:
            print(f"  $env:{key} = {quote(env[key])}")
    script = os.path.join(HERE, "server.py")
    print(f"  & {quote(sys.executable)} {quote(script)} --login")
    print("登录时会使用交互式专用窗口，完成后转到后台桌面。安装脚本不会启动豆包。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="安装自检或只输出 MCP 配置")
    parser.add_argument("--print-config", action="store_true", help="仅向标准输出写 JSON，不安装、不写文件、不连接")
    parser.add_argument("--installed", nargs="?", const="doubao-client-mcp", metavar="COMMAND",
                        help="使用现有的命令行入口，省略路径时在 PATH 中查找")
    parser.add_argument("--port", help="选择 CDP 端口")
    parser.add_argument("--isolated", action="store_true",
                        help="只使用独立实例，未设置端口时用 9333")
    parser.add_argument("--background-desktop", action="store_true",
                        help="使用后台桌面的独立实例，未设置端口时用 9444")
    parser.add_argument("--managed-background", action="store_true",
                        help="专用后台按需启动并在空闲时正常退出")
    parser.add_argument("--idle-seconds", type=int, metavar="SECONDS",
                        help="托管模式或普通后台 stdio 服务的空闲退出秒数")
    args = parser.parse_args(argv)
    if args.installed is not None and not args.print_config:
        parser.error("--installed 请与 --print-config 一起使用")
    try:
        cfg = build_config(port=args.port, isolated=args.isolated, installed=args.installed,
                           background_desktop=args.background_desktop, managed_background=args.managed_background,
                           idle_seconds=args.idle_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    if args.print_config:
        # JSON ASCII 转义保证非 UTF-8 管道中的中文路径仍可无损解析。
        print(json.dumps(cfg, indent=2))
        return

    print("=" * 60)
    print("调用豆包工具 · 安装自检")
    print("=" * 60)

    if not check_python():
        sys.exit(1)
    if not check_deps():
        sys.exit(1)

    client = check_client()
    created = write_mcp(config=cfg)

    env = cfg["mcpServers"]["doubao-client"].get("env", {})
    if env.get("DOUBAO_DESKTOP") == "background":
        _login_hint(env)
    cdp_ok = _check_config(cfg, created)

    print("\n" + "=" * 60)
    if client and cdp_ok:
        print("全部就绪" if created else "客户端就绪，已有 MCP 配置请自行核对")
        print("=" * 60)
        print("\n可在 MCP 宿主接入后调用 doubao_doctor 复查状态。")
        print("\n接入 MCP：")
        print(f"  把 {TARGET_MCP} 的内容合并到你所用智能体的 MCP 配置里")
    else:
        print("还有问题待解决")
        print("=" * 60)
        if not client:
            print("\n  · 未找到豆包客户端，请先安装")
        if not cdp_ok:
            print("\n  · 客户端尚未就绪，按上面第 5 步的说明操作")
            print("    配置好后重新运行本脚本验证")


if __name__ == "__main__":
    main()
