# -*- coding: utf-8 -*-
"""
一键安装 / 自检脚本

做的事：
  1. 检查 Python 版本
  2. 检查并安装依赖（requests、websocket-client）
  3. 找豆包客户端
  4. 生成 mcp.local.json（路径按当前机器填）
  5. 检查 CDP 是否可用（客户端是否带调试端口启动）
  6. 打印下一步操作

用法：
    python install.py
"""
import os
import sys
import json
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET_MCP = os.path.join(HERE, "mcp.local.json")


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


def check_deps():
    step(2, "检查依赖")
    missing = []
    for mod, pkg in [("requests", "requests"),
                     ("websocket", "websocket-client")]:
        try:
            __import__(mod)
            ok(f"{pkg} 已安装")
        except ImportError:
            missing.append(pkg)
            fail(f"{pkg} 未安装")

    if missing:
        print(f"\n    正在安装: {' '.join(missing)}")
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet"] + missing,
            capture_output=True, text=True)
        if r.returncode == 0:
            ok("安装完成")
        else:
            fail(f"安装失败: {r.stderr[:300]}")
            print(f"    请手动执行: pip install {' '.join(missing)}")
            return False
    return True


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


def write_mcp(path_python=None):
    step(4, "生成 mcp.local.json")
    cfg = {
        "mcpServers": {
            "doubao-client": {
                "type": "stdio",
                "command": path_python or sys.executable,
                "args": [os.path.join(HERE, "server.py")],
                "cwd": HERE,
            }
        }
    }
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


def check_cdp():
    step(5, "检查 CDP 连接")
    try:
        from doubao_client_mcp.cdp_client import DoubaoCDP
    except Exception as e:
        fail(f"导入失败: {e}")
        return False

    st = DoubaoCDP().status()
    if st.get("cdp_alive"):
        ok(f"CDP 端口 {st['port']} 可用")
        if st.get("has_input") and st.get("logged_in"):
            ok("界面就绪且已登录")
            return True
        warn(f"CDP 通了但界面未就绪: has_input={st.get('has_input')}, "
             f"logged_in={st.get('logged_in')}")
        print("    → 稍等几秒再试，或检查是否停在登录页")
        return False

    fail("CDP 端口不可用")
    print("\n    需要让豆包带调试端口启动。两种方式：")
    print("\n    方式 A（推荐）：改桌面快捷方式")
    print("      右键豆包图标 → 属性 → 「目标」框末尾加一个空格和：")
    print("      --remote-debugging-port=9222")
    print("      （不需要 --remote-allow-origins=*，连接已 suppress_origin，见 README）")
    print("\n    方式 B：命令行启动")
    from doubao_client_mcp.cdp_client import CLIENT_EXE
    print(f'      "{CLIENT_EXE}" --remote-debugging-port=9222')
    print("\n    注意：如果豆包已在运行，必须先完全退出再启动。")
    return False


def main():
    print("=" * 60)
    print("调用豆包工具 · 安装自检")
    print("=" * 60)

    if not check_python():
        sys.exit(1)
    if not check_deps():
        sys.exit(1)

    client = check_client()
    created = write_mcp()

    cdp_ok = check_cdp()

    print("\n" + "=" * 60)
    if client and cdp_ok:
        print("全部就绪" if created else "客户端就绪，已有 MCP 配置请自行核对")
        print("=" * 60)
        print("\n试一下：")
        sample = json.dumps({"question": "你好"}, ensure_ascii=False)
        print(f'  python "{os.path.join(HERE, "server.py")}" '
              f'--call doubao_ask --args {json.dumps(sample, ensure_ascii=False)}')
        print("\n接入 MCP：")
        print(f"  把 {TARGET_MCP} 的内容合并到你所用智能体的 MCP 配置里")
    else:
        print("还有问题待解决")
        print("=" * 60)
        if not client:
            print("\n  · 未找到豆包客户端，请先安装")
        if not cdp_ok:
            print("\n  · CDP 未开启，按上面第 5 步的说明操作")
            print("    配置好后重新运行本脚本验证")


if __name__ == "__main__":
    main()
