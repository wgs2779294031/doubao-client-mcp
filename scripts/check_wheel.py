"""Python 3.11+，已备好运行依赖、pip>=22.3、setuptools>=68 和 wheel 后离线执行。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import venv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_mcp_stdio import smoke, source_smoke


def main():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    expected = project["version"]
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=build) as temp:
        work = Path(temp)
        # 在临时副本构建，避免旧 build/ 或 egg-info 混进新包。
        source = work / "source"
        shutil.copytree(ROOT / "doubao_client_mcp", source / "doubao_client_mcp",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in ("README.md", "LICENSE", "pyproject.toml"):
            shutil.copy2(ROOT / name, source)
        env = dict(os.environ, TMP=temp, TEMP=temp, TMPDIR=temp, PIP_NO_INDEX="1",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_CACHE_DIR="1",
                   DOUBAO_MCP_STATE_DIR=temp, DOUBAO_MCP_LOCK_DIR=temp, DOUBAO_MCP_SHOT_DIR=temp)
        env["PIP_CONFIG_FILE"] = os.devnull
        for name in ("PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER"):
            env.pop(name, None)
        pip = [sys.executable, "-m", "pip"]
        subprocess.run([*pip, "wheel", "--no-deps", "--no-build-isolation", str(source)],
                       cwd=work, env=env, check=True)
        wheel, = work.glob("*.whl")
        # 只复用已安装的运行依赖。强制安装本次 wheel，检查包确实来自新环境。
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        target = work / "venv"
        venv.EnvBuilder(system_site_packages=True, with_pip=False).create(target)
        windows = os.name == "nt"
        scripts = target / ("Scripts" if windows else "bin")
        python = scripts / ("python.exe" if windows else "python")
        subprocess.run([*pip, "--python", str(python), "install", "--no-deps",
                        "--ignore-installed", str(wheel)], cwd=work, env=env, check=True)
        probe = """
from importlib.metadata import distribution
from pathlib import Path
import json, sys
import doubao_client_mcp as package
dist = distribution("doubao-client-mcp")
for path in (dist.locate_file(""), package.__file__):
    Path(path).resolve().relative_to(Path(sys.prefix).resolve())
print(json.dumps([dist.version, package.__version__]))
"""
        versions = json.loads(subprocess.check_output(
            [str(python), "-c", probe], cwd=work, env=env))
        assert versions == [expected, expected], (expected, versions)
        command = scripts / ("doubao-client-mcp.exe" if windows else "doubao-client-mcp")
        source_version, source_tools = source_smoke(env)
        wheel_version, wheel_tools = smoke([str(command)], work, env)
        assert source_version == wheel_version == expected, (source_version, wheel_version, expected)
        assert source_tools == wheel_tools, "wheel tools/list differs from source"
        print(f"{wheel.name}: versions, console entry point and tools/list OK")


if __name__ == "__main__":
    main()
