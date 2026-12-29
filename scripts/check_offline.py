"""逐个运行审计和离线测试，避免脚本之间的全局替换互相影响。"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

# 同时保护测试脚本启动的 Python 子进程，防止误连本机已运行的客户端。
OFFLINE_GUARD = """
import sys
def _offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise OSError("Network access disabled for offline tests")
sys.addaudithook(_offline)
"""


def main():
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", DOUBAO_E2E="0")
    # A developer may have configured the real desktop in this shell. Tests own
    # their mode, storage and ports, and never opt in to GUI fixtures implicitly.
    for key in list(env):
        if key.startswith("DOUBAO_") and key != "DOUBAO_E2E":
            env.pop(key)
    tests = sorted(p for p in (ROOT / "tests").rglob("test_*.py") if p.name != "test_e2e.py")
    scripts = [ROOT / "audit_selftest.py", ROOT / "audit.py", *tests]
    (ROOT / "build").mkdir(exist_ok=True)
    failed = []
    for path in scripts:
        print(f"--- {path.relative_to(ROOT)}", flush=True)
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as temp:
            (Path(temp) / "sitecustomize.py").write_text(OFFLINE_GUARD, encoding="utf-8")
            env.update(TMP=temp, TEMP=temp, TMPDIR=temp, PYTHONPATH=temp,
                       DOUBAO_MCP_STATE_DIR=temp, DOUBAO_MCP_LOCK_DIR=temp,
                       DOUBAO_MCP_SHOT_DIR=temp)
            try:
                result = subprocess.run([sys.executable, str(path)], cwd=ROOT, env=env, timeout=120)
                if result.returncode:
                    failed.append(path.name)
            except subprocess.TimeoutExpired:
                failed.append(f"{path.name} (timeout)")
    if failed:
        raise SystemExit("Failed: " + ", ".join(failed))
    print(f"Passed {len(tests)} offline test scripts and both audits.")


if __name__ == "__main__":
    main()
